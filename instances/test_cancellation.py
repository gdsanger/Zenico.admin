from datetime import timedelta
from unittest.mock import patch

from django.contrib.admin.sites import site
from django.contrib.messages.storage.fallback import FallbackStorage
from django.test import RequestFactory, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from billing.models import StripeEvent
from core.services.webhook import StripeWebhookHandler
from customers.models import Customer, Plan, Subscription
from instances import cancellation
from instances.admin import InstanceAdmin
from instances.models import Instance
from instances.tasks import process_cancellations

SEND = 'core.services.mail.MailService.send'


@override_settings(
    PROVISIONING_AGENT_TOKEN='test-agent-token',
    ADMIN_NOTIFICATION_EMAIL='ops@example.com',
)
class CancellationBase(TestCase):
    def setUp(self):
        self.today = timezone.now().date()
        self.customer = Customer.objects.create(
            slug='acme', company_name='Acme', contact_name='Jo Doe',
            contact_email='jo@example.com', billing_email='billing@example.com',
            billing_address='Weg 1', billing_city='Berlin', billing_postal_code='10115',
        )
        self.subscription = Subscription.objects.create(
            customer=self.customer, plan=Plan.objects.filter(name='standard').first(),
            stripe_subscription_id='sub_1', stripe_status='canceled',
            user_seats_total=5, instance_seats_total=2,
        )
        # Nur der Versand ist ersetzt: die Templates werden wirklich gerendert
        patcher = patch(SEND, return_value=True)
        self.send = patcher.start()
        self.addCleanup(patcher.stop)

    def make(self, days_ago=None, **kwargs):
        defaults = dict(
            customer=self.customer, subscription=self.subscription, slug='acme',
            display_name='Acme', is_master=True, status='active',
            cancelled_at=None if days_ago is None else self.today - timedelta(days=days_ago),
        )
        defaults.update(kwargs)
        return Instance.objects.create(**defaults)

    def run_task(self, instance):
        result = process_cancellations()
        instance.refresh_from_db()
        return result

    def warned(self, days_ago):
        return timezone.now() - timedelta(days=days_ago)


class ProcessCancellationsTest(CancellationBase):
    def test_missed_day_is_caught_up(self):
        instance = self.make(3)
        self.run_task(instance)
        self.assertEqual(instance.status, 'read_only')

    def test_cancelled_instance_suspended_by_stripe_enters_flow(self):
        instance = self.make(0, status='suspended')
        self.run_task(instance)
        self.assertEqual(instance.status, 'read_only')

    def test_future_cancellation_is_untouched(self):
        instance = self.make(-1)
        self.run_task(instance)
        self.assertEqual(instance.status, 'active')

    def test_unpaid_instance_without_cancellation_is_never_deleted(self):
        instance = self.make(status='suspended')
        self.run_task(instance)
        self.assertEqual(instance.status, 'suspended')
        self.send.assert_not_called()

    def test_warning_is_sent_once(self):
        instance = self.make(76, status='read_only')
        self.assertEqual(self.run_task(instance)['warning_count'], 1)
        self.assertEqual(self.run_task(instance)['warning_count'], 0)
        self.assertEqual(self.send.call_count, 1)

    def test_failed_warning_is_retried(self):
        instance = self.make(75, status='read_only')
        self.send.return_value = False
        self.run_task(instance)
        self.assertIsNone(instance.deletion_warning_sent_at)
        self.send.return_value = True
        self.assertEqual(self.run_task(instance)['warning_count'], 1)

    def test_no_deletion_without_warning(self):
        instance = self.make(200, status='read_only')
        result = self.run_task(instance)
        self.assertEqual(instance.status, 'read_only')
        self.assertEqual((result['warning_count'], result['deleted_count']), (1, 0))
        expected = (self.today + timedelta(days=15)).strftime('%d.%m.%Y')
        self.assertIn(expected, self.send.call_args.kwargs['html_body'])

    def test_late_warning_postpones_deletion(self):
        instance = self.make(91, status='read_only', deletion_warning_sent_at=self.warned(14))
        self.run_task(instance)
        self.assertEqual(instance.status, 'read_only')

    def test_not_deleted_before_90_days(self):
        instance = self.make(89, status='read_only', deletion_warning_sent_at=self.warned(20))
        self.run_task(instance)
        self.assertEqual(instance.status, 'read_only')

    def test_deletion_is_only_requested_not_reported(self):
        instance = self.make(95, status='read_only', deletion_warning_sent_at=self.warned(20))
        self.assertEqual(self.run_task(instance)['deleted_count'], 1)
        self.assertEqual(instance.status, 'deprovisioning')
        self.send.assert_not_called()

    def test_live_subscription_blocks_warning_and_deletion(self):
        Subscription.objects.create(
            customer=self.customer, plan=self.subscription.plan,
            stripe_subscription_id='sub_2', stripe_status='active',
            user_seats_total=5, instance_seats_total=1,
        )
        due = self.make(95, status='read_only', deletion_warning_sent_at=self.warned(20))
        unwarned = self.make(80, status='read_only', slug='sub', is_master=False)
        self.run_task(due)
        unwarned.refresh_from_db()
        self.assertEqual(due.status, 'read_only')
        self.assertIsNone(unwarned.deletion_warning_sent_at)


class CancellationMailTest(CancellationBase):
    def test_all_mails_render_and_are_sent(self):
        instance = self.make(0, deprovision_error='NPM nicht erreichbar')
        calls = [
            (lambda: cancellation.send_cancellation_confirmation(instance, self.today), 'billing@example.com'),
            (lambda: cancellation.notify_admin_cancellation(instance, 'missing_feature', 'Text', 'Gantt'), 'ops@example.com'),
            (lambda: cancellation.send_read_only_notification(instance), 'billing@example.com'),
            (lambda: cancellation.send_deletion_warning(instance), 'billing@example.com'),
            (lambda: cancellation.send_deletion_completed(instance), 'billing@example.com'),
            (lambda: cancellation.notify_admin_deprovision_failed(instance), 'ops@example.com'),
        ]
        for call, recipient in calls:
            self.send.reset_mock()
            self.assertTrue(call())
            kwargs = self.send.call_args.kwargs
            self.assertEqual(kwargs['to'], recipient)
            self.assertIn('acme.zenico.app', kwargs['html_body'])
            self.assertIn('acme.zenico.app', kwargs['text_body'])
            self.assertNotEqual(kwargs['subject'], 'Zenico Admin Notification')
            if recipient == 'billing@example.com':
                self.assertIn('billing@zenico.app', kwargs['html_body'])


class SubscriptionDeletedWebhookTest(CancellationBase):
    def fire(self):
        event = {'data': {'object': {'id': 'sub_1', 'customer': 'cus_1'}}}
        db_event = StripeEvent.objects.create(
            stripe_event_id='evt_1', event_type='customer.subscription.deleted', payload={},
        )
        StripeWebhookHandler._handle_subscription_deleted(event, db_event)

    def test_cancelled_instances_become_read_only(self):
        self.subscription.cancelled_at = timezone.now()
        self.subscription.save()
        master = self.make(0)
        sub = self.make(slug='sub', is_master=False)
        self.fire()
        for instance in (master, sub):
            instance.refresh_from_db()
            self.assertEqual(instance.status, 'read_only')
            self.assertEqual(instance.cancelled_at, self.today)

    def test_without_cancellation_only_suspended(self):
        instance = self.make()
        self.fire()
        instance.refresh_from_db()
        self.assertEqual(instance.status, 'suspended')
        self.assertIsNone(instance.cancelled_at)


class DeprovisionApiTest(CancellationBase):
    AUTH = {'HTTP_AUTHORIZATION': 'Bearer test-agent-token'}

    def post(self, name, instance, data=None, **extra):
        return self.client.post(
            reverse(f'api:provisioning-{name}', args=[instance.id]),
            data=data or {}, content_type='application/json', **(extra or self.AUTH),
        )

    def listed(self):
        response = self.client.get(reverse('api:provisioning-to-deprovision'), **self.AUTH)
        return [item['slug'] for item in response.json()]

    def test_full_teardown(self):
        instance = self.make(95, status='deprovisioning')
        self.assertEqual(self.listed(), ['acme'])
        claim = self.post('claim-deprovision', instance)
        self.assertEqual(claim.status_code, 200)
        self.assertEqual(claim.json()['fqdn'], 'acme.zenico.app')
        self.assertEqual(self.listed(), [])
        self.assertEqual(self.post('claim-deprovision', instance).status_code, 409)

        self.assertEqual(self.post('deprovisioned', instance).status_code, 200)
        instance.refresh_from_db()
        self.assertEqual(instance.status, 'deprovisioned')
        self.assertIsNotNone(instance.deprovisioned_at)
        self.assertEqual(self.send.call_count, 1)

        # Wiederholte oder verspätete Meldungen ändern nichts mehr
        self.assertEqual(self.post('deprovisioned', instance).status_code, 409)
        self.assertEqual(self.post('deprovision-failed', instance).status_code, 409)
        self.assertEqual(self.send.call_count, 1)

    def test_only_released_instances_can_be_claimed(self):
        for status in ('active', 'suspended', 'read_only', 'deprovisioned'):
            instance = self.make(95, status=status)
            self.assertEqual(self.listed(), [])
            self.assertEqual(self.post('claim-deprovision', instance).status_code, 409)
            self.assertEqual(self.post('deprovisioned', instance).status_code, 409)
            instance.delete()

    def test_failure_is_visible_and_can_be_retried(self):
        instance = self.make(95, status='deprovisioning')
        self.post('claim-deprovision', instance)
        self.post('deprovision-failed', instance, {'error_message': 'NPM down'})
        instance.refresh_from_db()
        self.assertEqual(instance.status, 'deprovision_failed')
        self.assertEqual(instance.deprovision_error, 'NPM down')
        self.assertEqual(self.send.call_args.kwargs['to'], 'ops@example.com')
        self.assertEqual(self.listed(), [])

        run_action('retry_deprovisioning', instance)
        self.assertEqual(self.listed(), ['acme'])

    def test_requires_agent_token(self):
        instance = self.make(95, status='deprovisioning')
        for name in ('claim-deprovision', 'deprovisioned', 'deprovision-failed'):
            response = self.post(name, instance, HTTP_AUTHORIZATION='Bearer wrong')
            self.assertIn(response.status_code, (401, 403))
        instance.refresh_from_db()
        self.assertIsNone(instance.deprovision_claimed_at)


def run_action(name, instance):
    request = RequestFactory().post('/')
    request.session = {}
    request._messages = FallbackStorage(request)
    getattr(InstanceAdmin(Instance, site), name)(request, Instance.objects.filter(pk=instance.pk))


class RevokeCancellationTest(CancellationBase):
    def test_revoke_stops_deletion(self):
        instance = self.make(95, status='read_only', deletion_warning_sent_at=self.warned(20))
        run_action('revoke_cancellation', instance)
        self.run_task(instance)
        self.assertEqual(instance.status, 'active')
        self.assertIsNone(instance.cancelled_at)

    def test_revoke_is_too_late_during_teardown(self):
        instance = self.make(95, status='deprovisioning')
        run_action('revoke_cancellation', instance)
        instance.refresh_from_db()
        self.assertEqual(instance.status, 'deprovisioning')
