from flask import Blueprint, render_template, request, redirect, url_for, flash, session
from flask_app.routes.auth import login_required
from db import query_df, execute, fetchone
import hashlib, secrets
from flask import abort

admin_bp = Blueprint("admin", __name__)
hp = lambda p: hashlib.sha256(p.encode()).hexdigest()

def admin_required(f):
    from functools import wraps
    @wraps(f)
    def decorated(*args, **kwargs):
        if session.get("role") != "Owner":
            flash("Access denied.", "error")
            return redirect(url_for("home.dashboard"))
        return f(*args, **kwargs)
    return decorated

def sync_allowed(f):
    """Only the CHIRAG account can use bottom-left sync tools."""
    from functools import wraps
    @wraps(f)
    def decorated(*args, **kwargs):
        if session.get("username") != "CHIRAG":
            flash("Access denied.", "error")
            return redirect(url_for("home.dashboard"))
        return f(*args, **kwargs)
    return decorated

@admin_bp.route("/admin")
@login_required
@admin_required
def admin():
    session.setdefault("module_csrf", secrets.token_urlsafe(32))
    users    = query_df("SELECT id,username,role,tally_name,email,is_active,created_at,module_access FROM users ORDER BY role,username").to_dict("records")
    assigns  = query_df("SELECT * FROM salesperson_mapping ORDER BY agent_name,party_name LIMIT 100").to_dict("records")
    sync_log = query_df("SELECT * FROM sync_log ORDER BY synced_at DESC LIMIT 20").to_dict("records")
    settings = {}
    try:
        s = query_df("SELECT key, value FROM app_settings")
        settings = dict(zip(s['key'], s['value']))
    except Exception:
        pass
    return render_template("admin.html", users=users, settings=settings, assigns=assigns,
        sync_log=sync_log, no_credit=[], call_counts={}, role=session.get("role",""),
        agency_total=0, agency_with_mobile=0, agency_missing=[],
        credit_total=0, credit_with_period=0, credit_missing=[])

@admin_bp.route("/admin/missing-contacts")
@login_required
@sync_allowed
def missing_contacts():
    from missing_contact_report import report
    try:
        rows, message = report()
    except Exception as exc:
        rows, message = [], f"Report unavailable: {exc}"
    return render_template("missing_contacts.html", rows=rows, message=message)

@admin_bp.route("/admin/add-user", methods=["POST"])
@login_required
@admin_required
def add_user():
    f = request.form
    if not session.get("module_csrf") or not secrets.compare_digest(session["module_csrf"],f.get("module_csrf","")): abort(403)
    access=f.get("module_access","both")
    if access not in ("payment","task","both"): abort(400)
    try:
        execute("INSERT INTO users(username,password,role,tally_name,email,module_access) VALUES(%s,%s,%s,%s,%s,%s)",
            (f["username"],hp(f["password"]),"User",f.get("tally_name",""),f.get("email",""),access))
        flash(f"User {f['username']} created!", "success")
    except Exception as e:
        flash(str(e), "error")
    return redirect(url_for("admin.admin"))

@admin_bp.post("/admin/module-access")
@login_required
@admin_required
def module_access():
    f=request.form
    if not session.get("module_csrf") or not secrets.compare_digest(session["module_csrf"],f.get("module_csrf","")): abort(403)
    access=f.get("module_access")
    if access not in ("payment","task","both"): abort(400)
    execute("UPDATE users SET module_access=%s WHERE id=%s AND role<>'Owner'", (access,f.get("user_id")))
    flash("Module access updated", "success")
    return redirect(url_for("admin.admin"))

@admin_bp.route("/admin/reset-password", methods=["POST"])
@login_required
@admin_required
def reset_password():
    f = request.form
    execute("UPDATE users SET password=%s WHERE username=%s", (hp(f["password"]),f["username"]))
    flash(f"Password reset for {f['username']}!", "success")
    return redirect(url_for("admin.admin"))

@admin_bp.route("/admin/save-settings", methods=["POST"])
@login_required
def save_settings():
    f = request.form
    try:
        for key in ["priority_high", "priority_mid"]:
            val = f.get(key, "").strip()
            if val and val.isdigit():
                execute("UPDATE app_settings SET value=%s, updated_at=NOW() WHERE key=%s", (val, key))
        flash("Settings saved!", "success")
    except Exception as e:
        flash(f"Error: {e}", "error")
    return redirect(url_for("admin.admin"))

# ── Sync state ──────────────────────────────────────────────────────────────
import threading as _threading
_sync_lock  = _threading.Lock()
_sync_state = {"running": False, "status": "idle", "result": ""}

@admin_bp.route("/admin/sync-status")
@login_required
def sync_status():
    from flask import jsonify
    return jsonify(_sync_state)

# ── Tally Sync ───────────────────────────────────────────────────────────────
@admin_bp.route("/admin/sync", methods=["POST"])
@login_required
@sync_allowed
def trigger_sync():
    import threading, os
    global _sync_state
    if not _sync_lock.acquire(blocking=False):
        flash("Sync already running, please wait...", "warning")
        return redirect(url_for("admin.admin"))

    def _run_sync():
        global _sync_state
        _sync_state.update({"running": True, "status": "Syncing from Tally...", "result": ""})
        try:
            from sync_engine import run_full_sync
            results = run_full_sync()

            # Sync Master.xml
            if os.path.exists("Master.xml"):
                _sync_state["status"] = "Syncing master data..."
                import subprocess, sys
                subprocess.run([sys.executable, "sync_tally_master.py", "Master.xml"],
                               cwd=os.getcwd(), capture_output=True)

            # Expand truncated agency names
            _sync_state["status"] = "Expanding agency names..."
            from db import execute as _ex
            _ex(r"""UPDATE tickets t SET agency_name = tam.agency_name
                    FROM tally_agency_master tam
                    WHERE tam.agency_name LIKE t.agency_name || '%%'
                    AND LENGTH(tam.agency_name) > LENGTH(COALESCE(t.agency_name,''))
                    AND t.agency_name IS NOT NULL AND TRIM(t.agency_name) != ''
                    AND LOWER(t.agency_name) NOT IN ('nan','none','null')""")

            # Sync agency mobiles from Master.xml
            try:
                from auto_agency_mobile_sync import sync_agency_mobiles
                sync_agency_mobiles()
            except Exception as _ame:
                pass

            # Apply manual overrides only when the current party master has no agency
            _ex("""UPDATE tickets t SET agency_name = mo.agency_name
                    FROM manual_agency_override mo WHERE t.party_name = mo.party_name
                    AND NOT EXISTS (SELECT 1 FROM tally_party_master p
                        WHERE UPPER(TRIM(p.party_name))=UPPER(TRIM(t.party_name))
                        AND NULLIF(TRIM(p.agency_name),'') IS NOT NULL
                        AND LOWER(TRIM(p.agency_name)) NOT IN ('nan','none','null'))""")

            # The party master always wins after Tally sync and agency expansion.
            _ex("""UPDATE tickets t SET agency_name=p.agency_name
                    FROM tally_party_master p
                    WHERE UPPER(TRIM(t.party_name))=UPPER(TRIM(p.party_name))
                    AND NULLIF(TRIM(p.agency_name),'') IS NOT NULL
                    AND LOWER(TRIM(p.agency_name)) NOT IN ('nan','none','null')
                    AND t.agency_name IS DISTINCT FROM p.agency_name""")

            errors = [f"{k}: {v}" for k,v in results.items() if str(v).startswith("ERROR")]
            _sync_state["result"] = (
                f"Done with warnings: {'; '.join(errors[:2])}" if errors else
                f"Sync complete! Outstanding:{results.get('outstanding','?')} | Billwise:{results.get('billwise','?')}"
            )
            _sync_state["status"] = "done"
        except Exception as e:
            _sync_state["result"] = f"Sync error: {e}"
            _sync_state["status"] = "error"
        finally:
            _sync_state["running"] = False
            try: _sync_lock.release()
            except: pass

    _threading.Thread(target=_run_sync, daemon=True).start()
    flash("Sync started in background.", "info")
    return redirect(url_for("admin.admin"))

# Isolated agency/contact refresh (does not run full Tally sync)
@admin_bp.route("/admin/sync-<kind>", methods=["POST"])
@login_required
@sync_allowed
def targeted_master_sync(kind):
    if kind not in ("agency", "contact"):
        from flask import abort
        abort(404)
    if not _sync_lock.acquire(blocking=False):
        flash("Another sync is already running.", "warning")
        return redirect(url_for("home.dashboard"))

    def worker():
        _sync_state.update({"running": True, "status": f"Syncing {kind} from live Tally...", "result": ""})
        try:
            from agency_contact_sync import run_targeted_sync
            result = run_targeted_sync(kind)
            suffix = ("Existing nonblank agency details preserved."
                      if kind == "agency"
                      else "Party mobiles refreshed from current Tally data.")
            _sync_state["result"] = (
                f"{kind.title()} sync complete: "
                f"{result['party_updates']} master parties, "
                f"{result['ticket_updates']} tickets, "
                f"{result['agency_updates']} agency numbers updated. "
                + suffix
            )
            _sync_state["status"] = "done"
        except Exception as exc:
            _sync_state.update({"result": f"{kind.title()} sync failed: {exc}", "status": "error"})
        finally:
            _sync_state["running"] = False
            _sync_lock.release()

    _sync_state.update({"running": True, "status": f"Starting {kind} sync...", "result": ""})
    _threading.Thread(target=worker, daemon=True).start()
    flash(f"{kind.title()} sync started.", "info")
    return redirect(url_for("home.dashboard"))

# ── PDC Sync from pdc\pdc.xml (voucher format) ───────────────────────────────
@admin_bp.route("/admin/sync-pdc", methods=["POST"])
@login_required
@sync_allowed
def trigger_pdc_sync():
    import threading, os, re
    import xml.etree.ElementTree as ET
    from datetime import date as _d
    from db import get_conn, release_conn
    global _sync_state

    PDC_XML_PATH = r"D:\Followup\Project\pdc\pdc.xml"

    def _clean(p):
        return re.sub(r'\s*\(RR\d+\)\s*$','',p).strip()

    def _run_pdc():
        global _sync_state
        _sync_state.update({"running": True, "status": "Importing PDC from XML...", "result": ""})
        try:
            if not os.path.exists(PDC_XML_PATH):
                _sync_state.update({"result": f"ERROR: not found: {PDC_XML_PATH}", "status": "error"})
                return

            with open(PDC_XML_PATH,"rb") as f:
                raw = f.read()
            try:    text = raw.decode("utf-16", errors="ignore")
            except: text = raw.decode("utf-8",  errors="ignore")

            text = text.replace("UDF:","UDF_")
            text = re.sub(r"&#[0-9]+;","",text)
            text = text.replace("ALLLEDGERENTRIES.LIST","ALLLEDGERENTRIES")
            text = text.replace("BILLALLOCATIONS.LIST","BILLALLOCATIONS")
            text = text.replace("BANKALLOCATIONS.LIST","BANKALLOCATIONS")

            root     = ET.fromstring(text)
            vouchers = root.findall(".//VOUCHER")

            records = []
            for v in vouchers:
                party = _clean(v.findtext("PARTYLEDGERNAME","") or "")
                vno   = (v.findtext("VOUCHERNUMBER","") or "").strip()
                dt    = (v.findtext("DATE","") or "").strip()
                vdate = f"{dt[:4]}-{dt[4:6]}-{dt[6:8]}" if len(dt)==8 else None

                amt=0; inst_dt=""; chq_no=""; bank=""; bills=[]

                for ale in v.findall("ALLLEDGERENTRIES"):
                    if not party:
                        pf = (ale.findtext("PAYMENTFAVOURING","") or "").strip()
                        if pf: party = _clean(pf)
                    for bk in ale.findall("BANKALLOCATIONS"):
                        pd = (bk.findtext("PDCACTUALDATE","") or bk.findtext("INSTRUMENTDATE","") or "").strip()
                        if pd and len(pd)==8:
                            inst_dt = f"{pd[:4]}-{pd[4:6]}-{pd[6:8]}"
                        chq_no = (bk.findtext("INSTRUMENTNUMBER","") or chq_no).strip()
                        bank   = (bk.findtext("BANKNAME","") or bank).strip()
                        a = abs(float(bk.findtext("AMOUNT","0") or 0))
                        if a: amt = a
                    for ba in ale.findall("BILLALLOCATIONS"):
                        bn = (ba.findtext("NAME","") or "").strip()
                        if bn: bills.append(bn)

                cheque_dt = vdate
                if inst_dt and vdate:
                    try:
                        if _d.fromisoformat(inst_dt) >= _d.fromisoformat(vdate):
                            cheque_dt = inst_dt
                    except: pass

                if party and vno and cheque_dt and amt:
                    records.append((party, vno, cheque_dt, amt, ", ".join(bills),
                                    "Post Dated Receipt", chq_no, bank, vdate))

            conn = get_conn()
            cur  = conn.cursor()
            cur.execute("DELETE FROM pdc_entries")
            for r in records:
                cur.execute("""INSERT INTO pdc_entries
                    (party_name,voucher_number,cheque_date,amount,narration,
                     voucher_type,instrument_number,bank_name,voucher_date)
                    VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s)
                    ON CONFLICT (voucher_number,party_name,cheque_date)
                    DO UPDATE SET amount=EXCLUDED.amount""", r)

            # Commit the replaced PDC records, then use the exact same
            # overdue/PDC/on-account calculation as the full Tally sync.
            conn.commit()
            cur.close()
            release_conn(conn)
            _sync_state["status"] = "Recalculating net due and reopening tickets..."
            from sync_engine import recompute_net_due, apply_ticket_due_cycle
            recompute_net_due()
            apply_ticket_due_cycle()

            total = sum(r[3] for r in records)
            _sync_state["result"]  = f"PDC Import: {len(records)} entries | Rs {total:,.0f}"
            _sync_state["status"]  = "done"

        except Exception as e:
            _sync_state["result"] = f"PDC Error: {e}"
            _sync_state["status"] = "error"
        finally:
            _sync_state["running"] = False
            try: _sync_lock.release()
            except: pass

    if not _sync_lock.acquire(blocking=False):
        flash("Sync already running, please wait...", "warning")
        return redirect(url_for("admin.admin"))

    _threading.Thread(target=_run_pdc, daemon=True).start()
    flash("PDC import started...", "info")
    return redirect(url_for("admin.admin"))
