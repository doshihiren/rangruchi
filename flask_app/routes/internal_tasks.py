import secrets
from io import BytesIO
from werkzeug.utils import secure_filename
from flask import send_file
from datetime import date, time, datetime, timezone, timedelta
from uuid import uuid4
from flask import Blueprint, request, session, abort, jsonify, render_template
from psycopg2.extras import RealDictCursor, Json
from db import DBConn, fetchone, fetchall
from recurring_task_scheduler import today_ist

internal_tasks_bp = Blueprint("internal_tasks", __name__, url_prefix="/internal-tasks")
STATUSES = ("To Do", "In Progress", "Completed", "On Hold")
PRIORITIES = ("Low", "Medium", "High", "Urgent")

@internal_tasks_bp.before_request
def authorize():
    if not session.get("logged_in"):
        abort(401)
    user = fetchone("SELECT id,role,module_access FROM users WHERE id=%s AND is_active", (session.get("user_id"),))
    if not user or user["module_access"] not in ("task","both"):
        abort(403)
    from flask import g
    g.task_user = user
    if request.method != "GET":
        token = session.get("task_csrf", "")
        if not token or not secrets.compare_digest(token, request.headers.get("X-Task-CSRF", "")):
            abort(403)

def actor():
    from flask import g
    return g.task_user["id"], g.task_user["role"] == "Owner"

def payload():
    if request.mimetype == "multipart/form-data":
        if request.content_length is None or request.content_length > MAX_ATTACHMENT_BYTES + 262144: abort(413)
        import json
        try: data=json.loads(request.form.get("payload",""))
        except (ValueError,TypeError): abort(400)
    else:
        data = request.get_json(silent=True)
    if not isinstance(data, dict):
        abort(400)
    return data

def fields(data):
    try:
        title = data["title"].strip()
        priority = data.get("priority", "Medium")
        due = date.fromisoformat(data["due_date"]) if data.get("due_date") else None
        description = data.get("description", "").strip()
        party = data.get("related_party", "").strip()
        if not 1 <= len(title) <= 250 or priority not in PRIORITIES or len(description)>10000 or len(party)>250:
            raise ValueError()
        return title, description, party, priority, due
    except (KeyError, ValueError, TypeError, AttributeError):
        abort(400)

def active_assignee(cur, value):
    try:
        value = int(value)
    except (ValueError, TypeError):
        abort(400)
    cur.execute("SELECT id FROM users WHERE id=%s AND is_active AND module_access IN ('task','both')", (value,))
    if not cur.fetchone():
        abort(400)
    return value

def history(cur, task, who, action, details=None, recurrence=None):
    cur.execute("INSERT INTO internal_task_history(task_id,recurrence_id,actor_id,action,details) VALUES (%s,%s,%s,%s,%s)", (task,recurrence,who,action,Json(details or {})))

def locked_task(cur, task_id):
    uid, owner = actor()
    cur.execute("SELECT * FROM internal_tasks WHERE id=%s FOR UPDATE", (task_id,))
    t = cur.fetchone()
    if not t or t["archived_at"] or uid not in (t["assignee_id"],t["creator_id"]):
        abort(404)
    return t

@internal_tasks_bp.get("/")
def page():
    return render_template("internal_tasks.html")

@internal_tasks_bp.get("/data")
def listing():
    uid, owner = actor()
    session.setdefault("task_csrf", secrets.token_urlsafe(32))
    scope = request.args.get("scope", "mine")
    where, params = ["(t.assignee_id=%s OR t.creator_id=%s)"], [uid,uid]
    if scope == "mine":
        where.append("t.assignee_id=%s"); params.append(uid)
    elif scope == "created":
        where.append("t.creator_id=%s"); params.append(uid)
    elif scope != "all":
        abort(400)
    where.append("t.archived_at IS NULL")
    rows = fetchall("SELECT t.*,u.username AS assignee,c.username AS creator,c.role AS creator_role,(SELECT COUNT(*) FROM internal_task_comments m WHERE m.task_id=t.id AND m.author_id<>%s AND m.id>COALESCE((SELECT rr.last_read_comment_id FROM internal_task_read_receipts rr WHERE rr.task_id=t.id AND rr.user_id=%s),0)) AS unread_count,(SELECT COUNT(*) FROM internal_task_comments m WHERE m.task_id=t.id) AS remark_count,(SELECT MAX(m.created_at) FROM internal_task_comments m WHERE m.task_id=t.id) AS last_remark_at,latest_remark.body AS last_remark,latest_remark.username AS last_remark_author,latest_remark.created_at AS last_remark_created_at FROM internal_tasks t LEFT JOIN users u ON u.id=t.assignee_id LEFT JOIN users c ON c.id=t.creator_id LEFT JOIN LATERAL (SELECT m.body,mu.username,m.created_at FROM internal_task_comments m LEFT JOIN users mu ON mu.id=m.author_id WHERE m.task_id=t.id ORDER BY m.id DESC LIMIT 1) latest_remark ON TRUE WHERE " + " AND ".join(where) + " ORDER BY t.due_date NULLS LAST,t.id DESC", (uid,uid,*params))
    schedules = fetchall("SELECT * FROM internal_task_recurrences WHERE active AND (creator_id=%s OR assignee_id=%s) ORDER BY id DESC", (uid,uid))
    users = fetchall("SELECT id,username,role FROM users WHERE is_active AND module_access IN ('task','both') ORDER BY username")
    now=datetime.now(timezone(timedelta(hours=5,minutes=30)))
    today=now.date()
    for r in schedules:
        if r.get("reminder_time") is not None: r["reminder_time"]=r["reminder_time"].strftime("%H:%M")
    for t in rows:
        if t.get("reminder_time") is not None: t["reminder_time"]=t["reminder_time"].strftime("%H:%M")
        dates=[v for v in (t["due_date"],t["next_followup_date"]) if v is not None]
        t["work_bucket"] = ("done" if t["archived_at"] else "approval" if t["status"]=="Completed" else "today" if today in dates else "overdue" if any(v<today for v in dates) else "pending")
        t["reminder_due"]=bool(t["work_bucket"] in ("today","overdue") and t["next_followup_date"] and (t["next_followup_date"]<today or (t["next_followup_date"]==today and (not t["reminder_time"] or t["reminder_time"]<=now.strftime("%H:%M")))))
    response=jsonify(tasks=rows,schedules=schedules,users=users,owner=owner,user_id=uid,csrf=session["task_csrf"],today=today_ist().isoformat())
    response.headers["Cache-Control"]="no-store"
    return response

@internal_tasks_bp.post("/create")
def create():
    uid, owner = actor()
    data = payload()
    title, description, party, priority, due = fields(data)
    frequency = data.get("frequency", "")
    try:
        reminder = date.fromisoformat(data["next_followup_date"]) if data.get("next_followup_date") else None
        start = date.fromisoformat(data["start_date"]) if data.get("start_date") else due
        interval = int(data.get("repeat_interval",1))
        reminder_time=time.fromisoformat(data["reminder_time"]) if frequency and data.get("reminder_time") else None
        if reminder_time and reminder_time.tzinfo is not None: raise ValueError()
        end = date.fromisoformat(data["end_date"]) if data.get("end_date") else None
        if frequency and (not start or frequency not in ("day","week","month","year") or not 1<=interval<=365 or (end and end<start)):
            raise ValueError()
        if reminder is None:
            if not frequency: raise ValueError()
            reminder = start
        selected = data.get("assignee_ids", [data.get("assignee_id",uid)])
        if not isinstance(selected,list) or not 1<=len(selected)<=100:
            raise ValueError()
        selected = list(dict.fromkeys(int(v) for v in selected))
    except (ValueError,TypeError,KeyError,OverflowError):
        abort(400)
    if frequency and any(abs((v-start).days)>36500 for v in (due,reminder) if v is not None): abort(400)
    attachment = optional_attachment()
    group = str(uuid4()) if len(selected)>1 else None
    ids=[]
    with DBConn() as conn:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            for value in selected:
                assignee=active_assignee(cur,value)
                recurrence=None
                if frequency:
                    from recurring_task_scheduler import next_occurrence
                    nxt=next_occurrence(start,start,frequency,interval)
                    cur.execute("""INSERT INTO internal_task_recurrences(title,description,related_party,priority,assignee_id,creator_id,frequency,repeat_interval,first_due_date,next_due_date,end_date,active,assignment_group,deadline_offset_days,reminder_offset_days,phase2_dates,reminder_time) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,true,%s) RETURNING id""",(title,description,party,priority,assignee,uid,frequency,interval,start,nxt,end,not end or nxt<=end,group,(due-start).days if due else None,(reminder-start).days if reminder else None,reminder_time))
                    recurrence=cur.fetchone()["id"]
                    history(cur,None,uid,"Schedule created",recurrence=recurrence)
                cur.execute("""INSERT INTO internal_tasks(title,description,related_party,priority,due_date,assignee_id,creator_id,recurrence_id,occurrence_date,next_followup_date,assignment_group,reminder_time) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) RETURNING id""",(title,description,party,priority,due,assignee,uid,recurrence,start if recurrence else None,reminder,group,reminder_time))
                task=cur.fetchone()["id"]
                ids.append(task)
                history(cur,task,uid,"Created",recurrence=recurrence)
                if attachment: save_attachment(cur,task,uid,attachment)
    return jsonify(id=ids[0],ids=ids),201

@internal_tasks_bp.get("/<int:task_id>")
def detail(task_id):
    with DBConn() as conn:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            task=locked_task(cur,task_id)
            cur.execute("SELECT c.*,u.username,u.role FROM internal_task_comments c LEFT JOIN users u ON u.id=c.author_id WHERE task_id=%s ORDER BY c.id",(task_id,))
            comments=cur.fetchall()
            cur.execute("SELECT id,filename,octet_length(content) AS size,uploader_id,created_at FROM internal_task_attachments WHERE task_id=%s ORDER BY id",(task_id,))
            if task.get("reminder_time") is not None: task["reminder_time"]=task["reminder_time"].strftime("%H:%M")
            return jsonify(task=task,comments=comments,attachments=cur.fetchall(),history=[])

@internal_tasks_bp.post("/<int:task_id>/update")
def update(task_id):
    uid, owner=actor()
    data=payload()
    with DBConn() as conn:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            t=locked_task(cur,task_id)
            action=data.get("action")
            if action=="read":
                try: last=int(data.get("last_id",0))
                except (ValueError,TypeError): abort(400)
                cur.execute("INSERT INTO internal_task_read_receipts(task_id,user_id,last_read_comment_id) SELECT %s,%s,COALESCE(MAX(id),0) FROM internal_task_comments WHERE task_id=%s AND id<=%s ON CONFLICT(task_id,user_id) DO UPDATE SET last_read_comment_id=GREATEST(internal_task_read_receipts.last_read_comment_id,EXCLUDED.last_read_comment_id),updated_at=now()", (task_id,uid,task_id,last))
                return jsonify(ok=True)
            if t["archived_at"]: abort(409)
            if action in ("comment","status","progress"):
                if "next_followup_date" in data:
                    if t["creator_id"]!=uid: abort(403)
                    try: next_date=date.fromisoformat(data["next_followup_date"])
                    except (ValueError,TypeError): abort(400)
                    if next_date!=t["next_followup_date"]:
                        cur.execute("UPDATE internal_tasks SET next_followup_date=%s,updated_at=now() WHERE id=%s",(next_date,task_id))
                        history(cur,task_id,uid,"Next follow-up changed",{"from":str(t["next_followup_date"] or ""),"to":str(next_date)})
                elif action=="progress" and t["creator_id"]==uid and not t["recurrence_id"] and t["next_followup_date"] is None:
                    abort(400)
            if action in ("comment","progress"):
                if "status" in data:
                    stage=data["status"]
                    if stage not in STATUSES: abort(400)
                    if stage!=t["status"]:
                        if t["status"]=="Completed" and t["creator_id"]!=uid: abort(403)
                        cur.execute("UPDATE internal_tasks SET status=%s,completed_at=CASE WHEN %s='Completed' THEN now() ELSE NULL END,completed_by=%s,updated_at=now() WHERE id=%s",(stage,stage,uid if stage=="Completed" else None,task_id))
                        history(cur,task_id,uid,"Status changed",{"from":t["status"],"to":stage})
                body=data.get("body","")
                attachment=optional_attachment()
                if not isinstance(body,str) or len(body.strip())>10000 or (not body.strip() and not attachment and action!="progress"): abort(400)
                if body.strip():
                    cur.execute("INSERT INTO internal_task_comments(task_id,author_id,body) VALUES (%s,%s,%s)",(task_id,uid,body.strip()))
                    history(cur,task_id,uid,"Comment added")
                if attachment: save_attachment(cur,task_id,uid,attachment,notify=not bool(body.strip()))
            elif action=="status":
                status=data.get("status")
                if status not in STATUSES: abort(400)
                if uid not in (t["assignee_id"],t["creator_id"]) or (t["status"]=="Completed" and t["creator_id"]!=uid): abort(403)
                if status!=t["status"]:
                    cur.execute("UPDATE internal_tasks SET status=%s,completed_at=CASE WHEN %s='Completed' THEN now() ELSE NULL END,completed_by=%s,updated_at=now() WHERE id=%s",(status,status,uid if status=="Completed" else None,task_id))
                    history(cur,task_id,uid,"Status changed",{"from":t["status"],"to":status})
            elif action=="edit":
                if t["creator_id"]!=uid: abort(403)
                attachment=optional_attachment()
                title,description,party,priority,due=fields(data)
                assignee=active_assignee(cur,data.get("assignee_id",t["assignee_id"]))
                if assignee!=t["assignee_id"]: abort(400)
                try:
                    reminder=date.fromisoformat(data["next_followup_date"]) if data.get("next_followup_date") else (t["next_followup_date"] if t["recurrence_id"] else None)
                    if reminder is None and not t["recurrence_id"]: raise ValueError()
                except (ValueError,TypeError,KeyError): abort(400)
                cur.execute("UPDATE internal_tasks SET title=%s,description=%s,related_party=%s,priority=%s,due_date=%s,assignee_id=%s,next_followup_date=%s,updated_at=now() WHERE id=%s",(title,description,party,priority,due,assignee,reminder,task_id))
                history(cur,task_id,uid,"Edited",{"before":{k:str(t[k]) for k in ("title","description","related_party","priority","due_date","assignee_id")},"after":{"title":title,"description":description,"related_party":party,"priority":priority,"due_date":str(due),"assignee_id":assignee}})
                if attachment: save_attachment(cur,task_id,uid,attachment)
            elif action=="done_stop_recurrence":
                if t["creator_id"]!=uid: abort(403)
                if not t["recurrence_id"]: abort(400)
                cur.execute("SELECT * FROM internal_task_recurrences WHERE id=%s FOR UPDATE",(t["recurrence_id"],))
                r=cur.fetchone()
                if not r or r["creator_id"]!=uid: abort(403)
                cur.execute("UPDATE internal_task_recurrences SET active=false,updated_at=now() WHERE id=%s",(r["id"],))
                cur.execute("UPDATE internal_tasks SET archived_at=now(),archived_by=%s,updated_at=now() WHERE id=%s",(uid,task_id))
                history(cur,task_id,uid,"Done and recurrence stopped",{"previous_status":t["status"],"direct_closure":t["status"]!="Completed"},recurrence=r["id"])
                history(cur,None,uid,"Schedule stopped",recurrence=r["id"])
            elif action in ("archive","done"):
                if t["creator_id"]!=uid: abort(403)
                cur.execute("UPDATE internal_tasks SET archived_at=now(),archived_by=%s,updated_at=now() WHERE id=%s",(uid,task_id))
                history(cur,task_id,uid,"Done",{"previous_status":t["status"],"direct_closure":t["status"]!="Completed"})
            elif action=="reopen":
                if t["creator_id"]!=uid: abort(403)
                if t["status"]!="Completed": abort(409)
                cur.execute("UPDATE internal_tasks SET status='To Do',completed_at=NULL,completed_by=NULL,updated_at=now() WHERE id=%s",(task_id,))
                history(cur,task_id,uid,"Reopened")
            else: abort(400)
    return jsonify(ok=True)

@internal_tasks_bp.post("/schedule/<int:schedule_id>/edit")
def edit_schedule(schedule_id):
    uid, _ = actor()
    data = payload()
    with DBConn() as conn:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute("SELECT * FROM internal_task_recurrences WHERE id=%s FOR UPDATE",(schedule_id,))
            r=cur.fetchone()
            if not r or r["creator_id"]!=uid: abort(404)
            active=data.get("active",r["active"])
            if not isinstance(active,bool): abort(400)
            try:
                title=data.get("title",r["title"]).strip()
                description=data.get("description",r["description"] or "").strip()
                priority=data.get("priority",r["priority"])
                frequency=data.get("frequency",r["frequency"])
                interval=int(data.get("repeat_interval",r["repeat_interval"]))
                next_date=date.fromisoformat(data["next_due_date"])
                end=date.fromisoformat(data["end_date"]) if data.get("end_date") else None
                reminder=time.fromisoformat(data["reminder_time"]) if data.get("reminder_time") else None
                if not 1<=len(title)<=250 or len(description)>10000 or priority not in PRIORITIES or frequency not in ("day","week","month","year") or not 1<=interval<=365 or (reminder and reminder.tzinfo is not None):
                    raise ValueError()
                if active and end and end<next_date: raise ValueError()
                # Do not allow reusing dates already generated or silently skipping past work.
                cur.execute("SELECT MAX(occurrence_date) AS latest FROM internal_tasks WHERE recurrence_id=%s",(schedule_id,))
                latest=cur.fetchone()["latest"]
                if (next_date!=r["next_due_date"] or (active and not r["active"])) and (next_date<today_ist() or (latest and next_date<=latest)):
                    raise ValueError()
            except (ValueError,TypeError,KeyError,AttributeError,OverflowError):
                abort(400)
            anchor=next_date if next_date!=r["next_due_date"] or frequency!=r["frequency"] or interval!=r["repeat_interval"] else r["first_due_date"]
            # Keep existing reminder/deadline offsets; a newly timed schedule
            # without a reminder date gets a same-day reminder.
            offset=r["reminder_offset_days"]
            if reminder and offset is None: offset=0
            cur.execute("""UPDATE internal_task_recurrences SET title=%s,description=%s,priority=%s,frequency=%s,repeat_interval=%s,first_due_date=%s,next_due_date=%s,end_date=%s,reminder_time=%s,reminder_offset_days=%s,active=%s,updated_at=now() WHERE id=%s""",(title,description,priority,frequency,interval,anchor,next_date,end,reminder,offset,active,schedule_id))
            history(cur,None,uid,"Schedule edited",{"active":active,"frequency":frequency,"repeat_interval":interval,"next_due_date":str(next_date),"end_date":str(end or ""),"reminder_time":str(reminder or "")},recurrence=schedule_id)
    return jsonify(ok=True)

@internal_tasks_bp.post("/schedule/<int:schedule_id>/stop")
def stop(schedule_id):
    uid,owner=actor()
    with DBConn() as conn:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute("SELECT * FROM internal_task_recurrences WHERE id=%s FOR UPDATE",(schedule_id,))
            r=cur.fetchone()
            if not r or r["creator_id"]!=uid: abort(404)
            cur.execute("UPDATE internal_task_recurrences SET active=false,updated_at=now() WHERE id=%s",(schedule_id,))
            history(cur,None,uid,"Schedule stopped",recurrence=schedule_id)
    return jsonify(ok=True)

MAX_ATTACHMENT_BYTES = 10 * 1024 * 1024

def optional_attachment():
    if request.mimetype != "multipart/form-data":
        return None
    if request.content_length is None or request.content_length > MAX_ATTACHMENT_BYTES + 262144:
        abort(413)
    files=request.files.getlist("file")
    if not files: return None
    if len(files)!=1 or len(request.files)!=1: abort(400)
    file=files[0]
    filename=secure_filename(file.filename or "")
    if not filename or len(filename)>255: abort(400)
    content=file.stream.read(MAX_ATTACHMENT_BYTES+1)
    if len(content)>MAX_ATTACHMENT_BYTES: abort(413)
    if not content: abort(400)
    return filename,content

def save_attachment(cur,task_id,uid,attachment,notify=True):
    filename,content=attachment
    cur.execute("INSERT INTO internal_task_attachments(task_id,uploader_id,filename,content) VALUES (%s,%s,%s,%s) RETURNING id",(task_id,uid,filename,content))
    attachment_id=cur.fetchone()["id"]
    if notify:
        cur.execute("INSERT INTO internal_task_comments(task_id,author_id,body) VALUES (%s,%s,%s)",(task_id,uid,"Attachment added: "+filename))
    history(cur,task_id,uid,"Attachment added",{"attachment_id":attachment_id})
    return attachment_id

@internal_tasks_bp.post("/<int:task_id>/attachments")
def upload_attachment(task_id):
    uid, _ = actor()
    attachment=optional_attachment()
    if not attachment: abort(400)
    with DBConn() as conn:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            task=locked_task(cur,task_id)
            if task["archived_at"]: abort(409)
            attachment_id=save_attachment(cur,task_id,uid,attachment)
    return jsonify(id=attachment_id),201

@internal_tasks_bp.get("/<int:task_id>/attachments/<int:attachment_id>")
def download_attachment(task_id,attachment_id):
    with DBConn() as conn:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            locked_task(cur,task_id)
            cur.execute("SELECT filename,content FROM internal_task_attachments WHERE task_id=%s AND id=%s",(task_id,attachment_id))
            row=cur.fetchone()
            if not row: abort(404)
            filename=row["filename"]
            content=bytes(row["content"])
    response=send_file(BytesIO(content),mimetype="application/octet-stream",as_attachment=True,download_name=filename,max_age=0)
    response.headers["Cache-Control"]="private, no-store"
    response.headers["X-Content-Type-Options"]="nosniff"
    return response
