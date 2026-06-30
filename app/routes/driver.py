"""Driver blueprint"""
from flask import Blueprint, render_template, redirect, url_for, flash, request, jsonify
from flask_login import login_required, current_user
from functools import wraps
from datetime import datetime
import os
from werkzeug.utils import secure_filename

from app.models import db, Booking, Driver, BookingStatusEvent
from app.services.notifications import push_notification
from app.services.lifecycle import can_transition, can_view_waybill

driver_bp = Blueprint("driver", __name__)

def driver_required(f):
    @wraps(f)
    @login_required
    def decorated(*args, **kwargs):
        if current_user.role != "driver":
            flash("Access denied.", "error")
            return redirect(url_for("auth.login"))
        return f(*args, **kwargs)
    return decorated

@driver_bp.route("/")
@driver_required
def dashboard():
    from app.services.v19_adapter import driver_to_v19, booking_to_v19
    driver   = Driver.query.filter_by(user_id=current_user.id).first_or_404()
    active   = driver.bookings.filter(
                Booking.status.in_(["Driver Assigned","Collected","In Transit","Approaching Destination"])).all()
    completed = driver.bookings.filter_by(status="Delivered").count()
    return render_template("driver/dashboard.html",
        driver=driver_to_v19(driver),
        bookings=[booking_to_v19(b) for b in active],
        active_bookings=active, completed=completed)

@driver_bp.route("/bookings/<ref>/update", methods=["POST"])
@driver_required
def update_status(ref):
    driver  = Driver.query.filter_by(user_id=current_user.id).first_or_404()
    booking = Booking.query.filter_by(ref=ref, driver_id=driver.id).first_or_404()
    new_status = request.form.get("status")
    note       = request.form.get("note","")
    valid      = ["Collected","In Transit","Approaching Destination","Delivered"]
    if new_status in valid:
        ok, reason = can_transition(booking, new_status)
        if not ok:
            flash(reason, "error")
            return redirect(url_for("driver.dashboard"))
        if new_status == "Delivered" and not booking.pod_signed:
            pod_name = (request.form.get("pod_recipient_name") or "").strip()
            pod_note = (request.form.get("pod_note") or "").strip()
            pod_confirmed = request.form.get("pod_confirmed") == "1"
            if not pod_name or not pod_confirmed:
                flash("Delivery requires POD confirmation: enter the receiver name and tick the POD confirmation box.", "error")
                return redirect(url_for("driver.booking_detail", ref=ref))
            booking.pod_signed = True
            booking.pod_signed_at = datetime.utcnow()
            pod_file = request.files.get("pod_photo")
            if pod_file and pod_file.filename:
                upload_dir = os.path.join("app", "static", "pod_photos")
                os.makedirs(upload_dir, exist_ok=True)
                ext_name = secure_filename(pod_file.filename)
                filename = secure_filename(f"{booking.ref}_{datetime.utcnow().strftime('%Y%m%d%H%M%S')}_{ext_name}")
                pod_file.save(os.path.join(upload_dir, filename))
                note = (note + " | " if note else "") + f"POD photo uploaded: {filename}"
            if pod_note:
                note = (note + " | " if note else "") + f"POD note: {pod_note}"
            note = (note + " | " if note else "") + f"POD signed by {pod_name}"

        booking.status = new_status
        if new_status == "Delivered":
            booking.delivered_at = datetime.utcnow()
            driver.total_trips  += 1
            driver.status = "Active"
            if booking.vehicle:
                booking.vehicle.availability = "Available"
        event = BookingStatusEvent(booking_id=booking.id, status=new_status,
                                    note=note, actor=current_user.full_name)
        db.session.add(event)
        push_notification(booking.shipper.user_id, f"Shipment update — {booking.ref}",
                          f"Your shipment status: {new_status}." + (" POD proof has been captured and is available from booking details." if new_status == "Delivered" else ""),
                          type="info", ref_type="booking", ref_id=booking.ref)
        db.session.commit()
        flash(f"Status updated to {new_status}.", "success")
    return redirect(url_for("driver.dashboard"))


@driver_bp.route("/booking/<ref>")
@driver_required
def booking_detail(ref):
    from app.services.v19_adapter import booking_to_v19
    driver  = Driver.query.filter_by(user_id=current_user.id).first_or_404()
    booking = Booking.query.filter_by(ref=ref, driver_id=driver.id).first_or_404()
    return render_template("driver/booking_detail.html", title=booking.ref,
        booking=booking_to_v19(booking), driver=driver)


@driver_bp.route("/profile")
@driver_required
def profile():
    from app.services.v19_adapter import driver_to_v19
    driver = Driver.query.filter_by(user_id=current_user.id).first_or_404()
    return render_template("driver/profile.html", title="My profile", driver=driver_to_v19(driver))


@driver_bp.route("/chat")
@driver_required
def chat():
    from app.models import ChatMessage
    driver = Driver.query.filter_by(user_id=current_user.id).first_or_404()
    messages = ChatMessage.query.filter_by(driver_id=driver.id).order_by(ChatMessage.created_at).all()
    # mark supplier→driver messages read
    ChatMessage.query.filter_by(driver_id=driver.id, sender_role="supplier", is_read=False)\
        .update({"is_read": True})
    db.session.commit()
    return render_template("driver/chat.html", title="Chat with dispatcher", driver=driver, messages=messages)


@driver_bp.route("/chat/send", methods=["POST"])
@driver_required
def chat_send():
    from app.models import ChatMessage
    driver = Driver.query.filter_by(user_id=current_user.id).first_or_404()
    text = request.form.get("text", "").strip()
    issue_type = request.form.get("issue_type", "").strip() or None
    if text:
        db.session.add(ChatMessage(supplier_id=driver.supplier_id, driver_id=driver.id,
                                    sender_role="driver", text=text, issue_type=issue_type))
        db.session.commit()
        push_notification(driver.supplier.user_id,
            f"Message from {driver.name}" + (f" [{issue_type}]" if issue_type else ""), text,
            type="warning" if issue_type else "info", ref_type="driver_chat", ref_id=str(driver.id))
    return redirect(url_for("driver.chat"))


# ─── GPS update endpoint (called by driver app every 30s) ────────────────────
@driver_bp.route("/gps/update", methods=["POST"])
@driver_required
def gps_update():
    from app.models import Booking
    data = request.get_json(silent=True) or {}
    lat  = data.get("lat")
    lng  = data.get("lng")
    ref  = data.get("ref")
    if not (lat and lng and ref):
        return jsonify({"ok": False, "error": "Missing lat/lng/ref"}), 400

    driver = Driver.query.filter_by(user_id=current_user.id).first_or_404()
    booking = Booking.query.filter_by(ref=ref, driver_id=driver.id).first()
    if not booking:
        return jsonify({"ok": False, "error": "Booking not found for this driver"}), 404
    if booking.status not in ("Driver Assigned", "Collected", "In Transit", "Approaching Destination"):
        return jsonify({"ok": False, "error": "GPS updates are only allowed for active assigned trips"}), 403

    booking.gps_lat        = float(lat)
    booking.gps_lng        = float(lng)
    booking.gps_updated_at = datetime.utcnow()
    db.session.commit()
    return jsonify({"ok": True})


# ─── Live tracking JSON (polled by shipper tracking page) ────────────────────
@driver_bp.route("/gps/<ref>")
def gps_position(ref):
    """Public GPS endpoint — no login required, only returns position if In Transit."""
    from app.models import Booking
    booking = Booking.query.filter_by(ref=ref).first()
    if not booking or booking.status not in ("In Transit", "Collected", "Approaching Destination"):
        return jsonify({"tracking": False})
    return jsonify({
        "tracking":    True,
        "ref":         booking.ref,
        "status":      booking.status,
        "lat":         booking.gps_lat,
        "lng":         booking.gps_lng,
        "updatedAt":   booking.gps_updated_at.strftime("%H:%M:%S") if booking.gps_updated_at else None,
        "driver":      booking.driver.name if booking.driver else "—",
        "vehicle":     booking.vehicle.reg_number if booking.vehicle else "—",
        "destination": booking.delivery_city or "",
    })
