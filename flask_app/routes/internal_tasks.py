import secrets
from datetime import date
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
    user = fetchone("SELECT id,role FROM users WHERE id=%s AND is_active", (session.get("user_id"),))
    if not user or user["role"] not in ("Owner", "User"):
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
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        abort(400)
    return data

def fields(data):
    try:
        title = data["title"].strip()
        priority = data.get("priority", "Medium")
        due = date.fromisoformat(data["due_date"])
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
    cur.execute("SELECT id FROM users WHERE id=%s AND is_active", (value,))
    if not cur.fetchone():
        abort(400)
    return value

def history(cur, task, who, action, details=None, recurrence=None):
    cur.execute("INSERT INTO internal_task_history(task_id,recurrence_id,actor_id,action,details) VALUES (%s,%s,%s,%s,%s)", (task,recurrence,who,action,Json(details or {})))

def locked_task(cur, task_id):
    uid, owner = actor()
    cur.execute("SELECT * FROM internal_tasks WHERE id=%s FOR UPDATE", (task_id,))
    t = cur.fetchone()
    if not t or (not owner and uid not in (t["assignee_id"],t["creator_id"])):
        abort(404)
    if t["archived_at"] and not owner:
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
    where, params = ["TRUE"], []
    if not owner:
        where.extend(["(t.assignee_id=%s OR t.creator_id=%s)", "t.archived_at IS NULL"])
        params.extend([uid,uid])
    if scope == "mine":
        where.append("t.assignee_id=%s"); params.append(uid)
    elif scope == "created":
        where.append("t.creator_id=%s"); params.append(uid)
    if scope == "archived":
        if not owner: abort(403)
        where.append("t.archived_at IS NOT NULL")
    else:
        where.append("t.archived_at IS NULL")
    rows = fetchall("SELECT t.*,u.username AS assignee,c.username AS creator FROM internal_tasks t LEFT JOIN users u ON u.id=t.assignee_id LEFT JOIN users c ON c.id=t.creator_id WHERE " + " AND ".join(where) + " ORDER BY t.due_date,t.id DESC", tuple(params))
    schedules = fetchall("SELECT * FROM internal_task_recurrences ORDER BY id DESC" if owner else "SELECT * FROM internal_task_recurrences WHERE creator_id=%s AND assignee_id=%s ORDER BY id DESC", () if owner else (uid,uid))
    users = fetchall("SELECT id,username FROM users WHERE is_active ORDER BY username" if owner else "SELECT id,username FROM users WHERE id=%s AND is_active", () if owner else (uid,))
    return jsonify(tasks=rows,schedules=schedules,users=users,owner=owner,user_id=uid,csrf=session["task_csrf"],today=today_ist().isoformat())

@internal_tasks_bp.post("/create")
def create():
    uid, owner = actor()
    data = payload()
    title, description, party, priority, due = fields(data)
    frequency = data.get("frequency", "")
    with DBConn() as conn:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            assignee = active_assignee(cur, data.get("assignee_id",uid))
            if not owner and assignee != uid: abort(403)
            recurrence = None
            if frequency:
                try:
                    interval = int(data.get("repeat_interval",1))
                    end = date.fromisoformat(data["end_date"]) if data.get("end_date") else None
                    if frequency not in ("day","week","month","year") or not 1<=interval<=365 or (end and end<due): raise ValueError()
                except (ValueError,TypeError): abort(400)
                from recurring_task_scheduler import next_occurrence
                nxt = next_occurrence(due,due,frequency,interval)
                cur.execute("""INSERT INTO internal_task_recurrences(title,description,related_party,priority,assignee_id,creator_id,frequency,repeat_interval,first_due_date,next_due_date,end_date,active) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) RETURNING id""",(title,description,party,priority,assignee,uid,frequency,interval,due,nxt,end,not end or nxt<=end))
                recurrence=cur.fetchone()["id"]
                history(cur,None,uid,"Schedule created",recurrence=recurrence)
            cur.execute("""INSERT INTO internal_tasks(title,description,related_party,priority,due_date,assignee_id,creator_id,recurrence_id,occurrence_date) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s) RETURNING id""",(title,description,party,priority,due,assignee,uid,recurrence,due if recurrence else None))
            task=cur.fetchone()["id"]
            history(cur,task,uid,"Created",recurrence=recurrence)
    return jsonify(id=task),201

@internal_tasks_bp.get("/<int:task_id>")
def detail(task_id):
    with DBConn() as conn:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            task=locked_task(cur,task_id)
            cur.execute("SELECT c.*,u.username FROM internal_task_comments c LEFT JOIN users u ON u.id=c.author_id WHERE task_id=%s ORDER BY c.id",(task_id,))
            comments=cur.fetchall()
            cur.execute("SELECT h.*,u.username FROM internal_task_history h LEFT JOIN users u ON u.id=h.actor_id WHERE task_id=%s ORDER BY h.id",(task_id,))
            return jsonify(task=task,comments=comments,history=cur.fetchall())

@internal_tasks_bp.post("/<int:task_id>/update")
def update(task_id):
    uid, owner=actor()
    data=payload()
    with DBConn() as conn:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            t=locked_task(cur,task_id)
            if t["archived_at"]: abort(409)
            action=data.get("action")
            if action=="comment":
                body=data.get("body")
                if not isinstance(body,str) or not 1<=len(body.strip())<=10000: abort(400)
                if not owner and t["assignee_id"]!=uid: abort(403)
                cur.execute("INSERT INTO internal_task_comments(task_id,author_id,body) VALUES (%s,%s,%s)",(task_id,uid,body.strip()))
                history(cur,task_id,uid,"Comment added")
            elif action=="status":
                status=data.get("status")
                if status not in STATUSES: abort(400)
                if not owner and (t["assignee_id"]!=uid or t["status"]=="Completed"): abort(403)
                if status!=t["status"]:
                    cur.execute("UPDATE internal_tasks SET status=%s,completed_at=CASE WHEN %s='Completed' THEN now() ELSE NULL END,completed_by=%s,updated_at=now() WHERE id=%s",(status,status,uid if status=="Completed" else None,task_id))
                    history(cur,task_id,uid,"Status changed",{"from":t["status"],"to":status})
            elif action=="edit":
                if not owner and (t["creator_id"]!=uid or t["assignee_id"]!=uid or t["status"]=="Completed"): abort(403)
                title,description,party,priority,due=fields(data)
                assignee=active_assignee(cur,data.get("assignee_id",t["assignee_id"]))
                if not owner and assignee!=uid: abort(403)
                cur.execute("UPDATE internal_tasks SET title=%s,description=%s,related_party=%s,priority=%s,due_date=%s,assignee_id=%s,updated_at=now() WHERE id=%s",(title,description,party,priority,due,assignee,task_id))
                history(cur,task_id,uid,"Edited",{"before":{k:str(t[k]) for k in ("title","description","related_party","priority","due_date","assignee_id")},"after":{"title":title,"description":description,"related_party":party,"priority":priority,"due_date":str(due),"assignee_id":assignee}})
            elif action=="archive":
                if not owner: abort(403)
                cur.execute("UPDATE internal_tasks SET archived_at=now(),archived_by=%s,updated_at=now() WHERE id=%s",(uid,task_id))
                history(cur,task_id,uid,"Archived")
            else: abort(400)
    return jsonify(ok=True)

@internal_tasks_bp.post("/schedule/<int:schedule_id>/stop")
def stop(schedule_id):
    uid,owner=actor()
    with DBConn() as conn:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute("SELECT * FROM internal_task_recurrences WHERE id=%s FOR UPDATE",(schedule_id,))
            r=cur.fetchone()
            if not r or (not owner and (r["creator_id"]!=uid or r["assignee_id"]!=uid)): abort(404)
            cur.execute("UPDATE internal_task_recurrences SET active=false,updated_at=now() WHERE id=%s",(schedule_id,))
            history(cur,None,uid,"Schedule stopped",recurrence=schedule_id)
    return jsonify(ok=True)
