"""
Celery tasks for the instances app.
"""

import logging
from datetime import timedelta
from celery import shared_task
from django.db.models import Count
from django.utils import timezone
from instances import cancellation
from instances.models import InstanceHeartbeat, Instance

logger = logging.getLogger(__name__)


@shared_task
def cleanup_old_heartbeats():
    """
    Clean up old instance heartbeats, keeping only the last 30 per instance.
    This task runs daily via Celery Beat.
    """
    logger.info('Starting cleanup_old_heartbeats task')

    # Get all instances that have more than 30 heartbeats
    instances_with_heartbeats = (
        InstanceHeartbeat.objects
        .values('instance_id')
        .annotate(count=Count('id'))
        .filter(count__gt=30)
    )

    total_deleted = 0

    for item in instances_with_heartbeats:
        instance_id = item['instance_id']

        # Get heartbeats for this instance, ordered by received_at descending
        heartbeats = InstanceHeartbeat.objects.filter(
            instance_id=instance_id
        ).order_by('-received_at')

        # Get IDs of heartbeats to keep (last 30)
        ids_to_keep = list(heartbeats.values_list('id', flat=True)[:30])

        # Delete all heartbeats except the last 30
        deleted_count, _ = InstanceHeartbeat.objects.filter(
            instance_id=instance_id
        ).exclude(id__in=ids_to_keep).delete()

        total_deleted += deleted_count
        logger.debug(f'Deleted {deleted_count} heartbeats for instance {instance_id}')

    logger.info(f'Cleanup completed. Deleted {total_deleted} heartbeats total.')

    return {
        'deleted': total_deleted,
        'instances_processed': len(instances_with_heartbeats)
    }


@shared_task
def process_cancellations():
    """
    Process cancelled instances daily at 06:00 UTC.

    1. Subscription has ended -> read_only
    2. 75 days after the end -> deletion warning, sent once
    3. 90 days after the end and at least 15 days after the warning
       -> deprovisioning, the agent deletes the data

    All steps use "on or before" dates, so a missed run is caught up the next day.
    """
    logger.info('Starting process_cancellations task')
    today = timezone.now().date()
    instances = Instance.objects.select_related('customer', 'subscription')

    read_only_count = 0
    for instance in instances.filter(
        cancelled_at__lte=today,
        status__in=['active', 'suspended'],
    ):
        cancellation.start_read_only(instance)
        logger.info(f'Set instance {instance.fqdn} to read_only mode')
        read_only_count += 1

    warning_count = 0
    for instance in instances.filter(
        cancelled_at__lte=today - timedelta(days=cancellation.WARNING_AFTER_DAYS),
        status='read_only',
        deletion_warning_sent_at__isnull=True,
    ):
        if _skip_live_subscription(instance):
            continue
        if cancellation.send_deletion_warning(instance, today):
            logger.info(f'Sent deletion warning for {instance.fqdn}')
            warning_count += 1
        else:
            logger.error(f'Deletion warning for {instance.fqdn} not sent, retrying tomorrow')

    deleted_count = 0
    for instance in instances.filter(
        cancelled_at__lte=today - timedelta(days=cancellation.RETENTION_DAYS),
        status='read_only',
        deletion_warning_sent_at__date__lte=today - timedelta(days=cancellation.WARNING_NOTICE_DAYS),
    ):
        if _skip_live_subscription(instance):
            continue
        cancellation.request_deprovisioning(instance)
        logger.info(f'Requested deprovisioning of {instance.fqdn}')
        deleted_count += 1

    logger.info(
        f'Cancellation processing completed: '
        f'{read_only_count} set to read-only, '
        f'{warning_count} warnings sent, '
        f'{deleted_count} handed over for deletion'
    )

    return {
        'read_only_count': read_only_count,
        'warning_count': warning_count,
        'deleted_count': deleted_count,
    }


def _skip_live_subscription(instance):
    """Never warn about or delete an instance of a customer with a live subscription."""
    if not cancellation.has_live_subscription(instance):
        return False
    logger.error(
        f'Instance {instance.fqdn} is cancelled but the customer still has a live '
        f'subscription. Deletion is on hold, please check.'
    )
    return True
