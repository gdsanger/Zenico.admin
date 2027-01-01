"""
Lifecycle of a cancelled instance.

active/suspended -> read_only -> deprovisioning -> deprovisioned
                                       |                ^
                                       v                |
                              deprovision_failed -------+ (retry)

`cancelled_at` is the only marker of a cancellation. An instance that is
suspended for unpaid invoices has no `cancelled_at` and never enters this flow.
"""

import logging
from datetime import timedelta

from django.conf import settings
from django.utils import timezone

from core.services.audit import AuditAction, AuditService
from core.services.mail import MailService

logger = logging.getLogger(__name__)

RETENTION_DAYS = 90
WARNING_AFTER_DAYS = 75
WARNING_NOTICE_DAYS = RETENTION_DAYS - WARNING_AFTER_DAYS

# Stripe schreibt 'canceled', die lokalen Choices 'cancelled'.
ENDED_SUBSCRIPTION_STATUSES = ('canceled', 'cancelled', 'incomplete_expired')


def planned_deletion_date(instance, today=None):
    """
    Date on which the data may be deleted.

    Usually 90 days after the cancellation. The customer always gets the full
    notice period after the warning mail, so a late warning moves the date.
    """
    today = today or timezone.now().date()
    regular = instance.cancelled_at + timedelta(days=RETENTION_DAYS)
    if instance.deletion_warning_sent_at:
        notice_start = instance.deletion_warning_sent_at.date()
    else:
        notice_start = max(today, instance.cancelled_at + timedelta(days=WARNING_AFTER_DAYS))
    return max(regular, notice_start + timedelta(days=WARNING_NOTICE_DAYS))


def has_live_subscription(instance):
    """
    True if the customer still has a subscription that has not ended, for example
    because the cancellation was undone in Stripe or a new one was booked.
    """
    return instance.customer.subscriptions.exclude(
        stripe_status__in=ENDED_SUBSCRIPTION_STATUSES
    ).exists()


def _audit(instance, action, before, note, after=None):
    AuditService.log(
        action=action,
        resource_type='Instance',
        resource_id=str(instance.id),
        customer=instance.customer,
        instance_id=instance.id,
        before={'status': before},
        after={'status': instance.status, **(after or {})},
        note=note,
    )


def _send(to, template, context, subject):
    """Send a mail without ever raising. Returns True only if it was accepted."""
    try:
        return bool(MailService.send_template(
            to=to, template=template, context=context, subject_override=subject,
        ))
    except Exception:
        logger.exception('Exception while sending %s', template)
        return False


def start_read_only(instance):
    """Move a cancelled instance to read_only and inform the customer."""
    before = instance.status
    instance.status = 'read_only'
    instance.save(update_fields=['status', 'updated_at'])
    _audit(instance, AuditAction.INSTANCE_READ_ONLY, before, 'Subscription ended after cancellation')
    send_read_only_notification(instance)


def request_deprovisioning(instance):
    """Hand the instance over to the provisioning agent, which deletes the data."""
    before = instance.status
    instance.status = 'deprovisioning'
    instance.deprovision_claimed_at = None
    instance.deprovision_error = ''
    instance.save(update_fields=[
        'status', 'deprovision_claimed_at', 'deprovision_error', 'updated_at',
    ])
    _audit(instance, AuditAction.INSTANCE_DEPROVISIONING, before, 'Deletion requested')


def revoke_cancellation(instance):
    """Undo a cancellation: the instance becomes active again and is not deleted."""
    before = instance.status
    instance.status = 'active'
    instance.cancelled_at = None
    instance.cancelled_reason = ''
    instance.cancelled_reason_text = ''
    instance.cancelled_missing_feature = ''
    instance.deletion_warning_sent_at = None
    instance.save(update_fields=[
        'status', 'cancelled_at', 'cancelled_reason', 'cancelled_reason_text',
        'cancelled_missing_feature', 'deletion_warning_sent_at', 'updated_at',
    ])
    _audit(instance, AuditAction.INSTANCE_REACTIVATED, before, 'Cancellation revoked')


# ---------- Mails ----------

def send_cancellation_confirmation(instance, cancelled_at):
    return _send(
        instance.customer.billing_email,
        'cancellation_confirmation',
        {'customer': instance.customer, 'instance': instance, 'cancelled_at': cancelled_at},
        'Bestätigung Ihrer Zenico-Kündigung',
    )


def notify_admin_cancellation(instance, reason_category, reason_text, missing_feature):
    customer = instance.customer
    return _send(
        settings.ADMIN_NOTIFICATION_EMAIL,
        'admin_cancellation_notification',
        {
            'customer': customer,
            'instance': instance,
            'reason_category': reason_category,
            'reason_text': reason_text,
            'missing_feature': missing_feature,
        },
        f'Kündigung: {customer.company_name} ({customer.slug})',
    )


def send_read_only_notification(instance):
    return _send(
        instance.customer.billing_email,
        'read_only_notification',
        {
            'customer': instance.customer,
            'instance': instance,
            'deletion_date': planned_deletion_date(instance),
        },
        'Ihre Zenico-Instanz ist jetzt im Read-Only-Modus',
    )


def send_deletion_warning(instance, today=None):
    """Warn the customer once. Returns True if the mail went out."""
    today = today or timezone.now().date()
    deletion_date = planned_deletion_date(instance, today)
    days_remaining = (deletion_date - today).days
    sent = _send(
        instance.customer.billing_email,
        'deletion_warning',
        {
            'customer': instance.customer,
            'instance': instance,
            'deletion_date': deletion_date,
            'days_remaining': days_remaining,
        },
        f'Ihre Zenico-Daten werden in {days_remaining} Tagen gelöscht',
    )
    if sent:
        instance.deletion_warning_sent_at = timezone.now()
        instance.save(update_fields=['deletion_warning_sent_at', 'updated_at'])
    return sent


def send_deletion_completed(instance):
    return _send(
        instance.customer.billing_email,
        'deletion_completed',
        {'customer': instance.customer, 'instance': instance},
        'Ihre Zenico-Daten wurden gelöscht',
    )


def notify_admin_deprovision_failed(instance):
    return _send(
        settings.ADMIN_NOTIFICATION_EMAIL,
        'admin_deprovision_failed',
        {'customer': instance.customer, 'instance': instance, 'error': instance.deprovision_error},
        f'Abbau fehlgeschlagen: {instance.fqdn}',
    )
