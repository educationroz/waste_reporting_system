import datetime
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import SimpleTestCase, TestCase
from rest_framework.test import APIClient, APITestCase

from .models import Notification, Schedule, WasteRequest
from .route_optimizer import RouteOptimizer
from .views import _create_notification

User = get_user_model()


class RouteOptimizerTests(SimpleTestCase):
    def test_nearest_neighbor_route_includes_distance_and_metadata(self):
        optimizer = RouteOptimizer((0, 0))

        waypoints = optimizer.optimize_nearest_neighbor([
            (2, 'request', 0, 2, {'prediction': 'HIGH', 'confidence': 0.9, 'reviewed': True}),
            (1, 'bin', 0, 1, {}),
        ])

        self.assertEqual([point['id'] for point in waypoints], [1, 2])
        self.assertAlmostEqual(waypoints[0]['distance_from_previous'], 111.19, places=1)
        self.assertEqual(waypoints[1]['ml_prediction'], 'HIGH')
        self.assertEqual(waypoints[1]['ml_reviewed'], True)

        route_data = optimizer.get_route_data()
        self.assertEqual(route_data['total_stops'], 2)
        self.assertAlmostEqual(route_data['total_distance_km'], 222.39, places=1)
        self.assertEqual(route_data['start_location'], {'latitude': 0, 'longitude': 0})

    def test_empty_route_clears_previous_result(self):
        optimizer = RouteOptimizer((0, 0))
        optimizer.optimize_nearest_neighbor([(1, 'bin', 0, 1, {})])

        self.assertEqual(optimizer.optimize_nearest_neighbor([]), [])
        self.assertEqual(optimizer.get_route_data()['waypoints'], [])
        self.assertEqual(optimizer.get_route_data()['total_distance_km'], 0.0)


class LiveSyncTests(TestCase):
    """Every mutation that a live page depends on must push WS + notify."""

    def setUp(self):
        self.admin = User.objects.create_user(username='liveadmin', password='pw', role='admin')
        self.citizen = User.objects.create_user(
            username='livecit', password='pw', role='user', email='livecit@example.com')
        self.client = APIClient()

    def _request(self, **kwargs): 
        from django.utils import timezone
        defaults = dict(pickup_address='Live addr', scheduled_date=timezone.now(), status='pending')
        defaults.update(kwargs)
        return WasteRequest.objects.create(**defaults)

    def test_stats_endpoint_admin_only_and_counts(self):
        from django.utils import timezone
        import datetime
        self._request(user=self.citizen, status='pending')
        self._request(
            user=self.citizen, status='pending',
            scheduled_date=timezone.now() - datetime.timedelta(days=3))
        self.client.force_authenticate(self.citizen)
        self.assertEqual(self.client.get('/api/waste-requests/stats/').status_code, 403)
        self.client.force_authenticate(self.admin)
        resp = self.client.get('/api/waste-requests/stats/')
        self.assertEqual(resp.status_code, 200, resp.content)
        data = resp.json()
        self.assertEqual(data['pending'], 2)
        self.assertEqual(data['overdue'], 1)

    def test_mine_counts_for_citizen(self):
        self._request(user=self.citizen, status='pending')
        self._request(user=self.citizen, status='completed')
        self.client.force_authenticate(self.citizen)
        resp = self.client.get('/api/waste-requests/mine_counts/')
        self.assertEqual(resp.status_code, 200, resp.content)
        self.assertEqual(resp.json()['pending'], 1)
        self.assertEqual(resp.json()['completed'], 1)

    def test_bulk_cancel_pushes_and_notifies(self):
        wr = self._request(user=self.citizen, status='pending')
        self.client.force_authenticate(self.admin)
        with patch('api_app.views._push_ws_request_update') as push, \
             patch('api_app.views._create_notification') as notif:
            resp = self.client.post('/api/waste-requests/bulk_cancel/', {'ids': [wr.id]}, format='json')
            self.assertEqual(resp.status_code, 200, resp.content)
            push.assert_called_with(wr.id, 'cancelled', self.admin.username)
            self.assertTrue(notif.called)

    def test_claim_request_pushes_ws(self):
        from api_app.models import Driver
        user = User.objects.create_user(username='livedrv', password='pw', role='driver')
        driver = Driver.objects.get(user=user)
        driver.zone = 'central'
        driver.save(update_fields=['zone'])
        wr = self._request(status='pending', zone='central')
        self.client.force_authenticate(user)
        with patch('api_app.views._push_ws_request_update') as push:
            resp = self.client.post(f'/api/waste-requests/{wr.id}/claim_request/')
            self.assertEqual(resp.status_code, 200, resp.content)
            push.assert_called_with(wr.id, 'assigned', user.username)

    def test_chart_data_admin_only(self):
        self.client.force_authenticate(self.citizen)
        self.assertEqual(self.client.get('/api/waste-requests/chart_data/').status_code, 403)
        self.client.force_authenticate(self.admin)
        resp = self.client.get('/api/waste-requests/chart_data/')
        self.assertEqual(resp.status_code, 200, resp.content)
        data = resp.json()
        self.assertIn('labels', data['over_time'])
        self.assertIn('data', data['by_type'])
        self.assertIn('data', data['by_zone'])

    def test_admin_log_recent_feed(self):
        from api_app.models import AdminLog
        self.client.force_authenticate(self.citizen)
        self.assertEqual(self.client.get('/api/admin-logs/recent/').status_code, 403)
        self.client.force_authenticate(self.admin)
        AdminLog.objects.create(
            admin_user=self.admin, action='create', content_type='WasteRequest',
            object_id=1, object_description='created #1')
        resp = self.client.get('/api/admin-logs/recent/?limit=5')
        self.assertEqual(resp.status_code, 200, resp.content)
        self.assertEqual(len(resp.json()), 1)
        first_id = resp.json()[0]['id']
        self.assertEqual(
            self.client.get(f'/api/admin-logs/recent/?since_id={first_id}').json(), [])

    def test_entity_event_fans_out_to_both_groups(self):
        from api_app import views as views_mod
        calls = []

        class FakeLayer:
            def group_send(self, group, payload):
                calls.append((group, payload))

        with patch.object(views_mod, 'CHANNEL_LAYER', FakeLayer()):
            with patch('api_app.views.async_to_sync', side_effect=lambda fn: fn):
                views_mod._push_ws_entity_event('driver', 'update', 7)
        groups = {group for group, _ in calls}
        self.assertEqual(groups, {'request_updates', 'driver_locations'})
        payload = calls[0][1]
        self.assertEqual(payload['type'], 'broadcast_entity_update')
        self.assertEqual(payload['entity'], 'driver')
        self.assertEqual(payload['object_id'], 7)
        self.assertEqual(payload['audience'], 'admin')

    def test_soft_delete_and_restore_push_deleted_flag(self):
        wr = self._request(user=self.citizen, status='pending')
        self.client.force_authenticate(self.citizen)
        with patch('api_app.views._push_ws_request_update') as push:
            self.assertEqual(
                self.client.patch(f'/api/waste-requests/{wr.id}/soft_delete/').status_code, 200)
            push.assert_called_with(wr.id, 'pending', self.citizen.username, deleted=True)
        with patch('api_app.views._push_ws_request_update') as push:
            self.assertEqual(
                self.client.patch(f'/api/waste-requests/{wr.id}/restore/').status_code, 200)
            push.assert_called_with(wr.id, 'pending', self.citizen.username)


class OverdueLogicTests(TestCase):
    """Grace-based overdue: fresh submissions never pop up; old stuck ones do."""

    def _request(self, **kwargs):
        from django.utils import timezone
        defaults = dict(
            pickup_address='Test address',
            scheduled_date=timezone.now(),
            status='pending',
        )
        defaults.update(kwargs)
        return WasteRequest.objects.create(**defaults)

    def test_fresh_submission_is_not_overdue(self):
        from django.utils import timezone
        from .models import filter_overdue
        self._request(scheduled_date=timezone.now())
        self.assertEqual(filter_overdue(WasteRequest.objects.all()).count(), 0)

    def test_old_open_request_is_overdue_oldest_first(self):
        from django.utils import timezone
        from .models import filter_overdue
        now = timezone.now()
        old = self._request(scheduled_date=now - datetime.timedelta(days=5))
        mid = self._request(scheduled_date=now - datetime.timedelta(days=2))
        self._request(scheduled_date=now)  # fresh — excluded
        done = self._request(scheduled_date=now - datetime.timedelta(days=9), status='completed')
        rows = list(filter_overdue(WasteRequest.objects.all()).order_by('scheduled_date'))
        self.assertEqual([r.id for r in rows], [old.id, mid.id])
        self.assertNotIn(done.id, [r.id for r in rows])

    def test_deleted_and_terminal_excluded(self):
        from django.utils import timezone
        from .models import filter_overdue
        now = timezone.now()
        old = now - datetime.timedelta(days=4)
        self._request(scheduled_date=old, is_deleted=True)
        self._request(scheduled_date=old, status='cancelled')
        self.assertEqual(filter_overdue(WasteRequest.objects.all()).count(), 0)

    def test_tiers_and_flags(self):
        from django.utils import timezone
        from .models import is_request_stale, overdue_tier
        now = timezone.now()
        wr = self._request(scheduled_date=now - datetime.timedelta(hours=30))
        self.assertEqual(overdue_tier(wr, now), 'overdue')
        wr2 = self._request(scheduled_date=now - datetime.timedelta(days=4))
        self.assertEqual(overdue_tier(wr2, now), 'long')
        wr3 = self._request(scheduled_date=now - datetime.timedelta(days=10))
        self.assertEqual(overdue_tier(wr3, now), 'critical')
        # stale: updated_at untouched 48h+ (backdate via queryset update)
        stale = self._request(scheduled_date=now - datetime.timedelta(days=3))
        WasteRequest.objects.filter(pk=stale.pk).update(
            updated_at=now - datetime.timedelta(hours=50))
        stale.refresh_from_db()
        self.assertTrue(is_request_stale(stale, now))

    def test_overdue_api_admin_only(self):
        from django.utils import timezone
        admin = User.objects.create_user(username='oadmin', password='pw', role='admin')
        citizen = User.objects.create_user(username='ocit', password='pw', role='user')
        self._request(scheduled_date=timezone.now() - datetime.timedelta(days=3))
        client = APIClient()
        client.force_authenticate(citizen)
        self.assertEqual(client.get('/api/waste-requests/overdue/').status_code, 403)
        client.force_authenticate(admin)
        resp = client.get('/api/waste-requests/overdue/')
        self.assertEqual(resp.status_code, 200, resp.content)
        row = resp.json()[0]
        self.assertEqual(row['tier'], 'long')
        self.assertTrue(row['unassigned'])
        self.assertIn('age_hours', row)

class BackupRestoreTests(APITestCase):
    def setUp(self):
        # Backup/restore is gated by IsSuperAdminUser, not just role='admin'.
        # Without is_superadmin these tests get a 403 and fail for the wrong
        # reason (they are asserting 400-level validation behaviour).
        self.admin = User.objects.create_user(
            username='admin1',
            password='pw',
            role='admin',
            is_staff=True,
            is_superadmin=True,
        )
        self.client.force_authenticate(self.admin)

    def test_restore_without_confirm_flag_is_rejected(self):
        backup_response = self.client.post('/api/database-backups/backup/')
        file_name = backup_response.json()['file_name']
        download = self.client.get(f'/api/database-backups/download/?file_name={file_name}')
        uploaded = SimpleUploadedFile(file_name, b''.join(download.streaming_content), content_type='application/json')

        # No 'confirm' field at all
        restore_response = self.client.post(
            '/api/database-backups/restore/',
            {'backup_file': uploaded},
            format='multipart',
        )
        self.assertEqual(restore_response.status_code, 400, restore_response.content)

    def test_restore_rejects_invalid_json(self):
        bad_file = SimpleUploadedFile('bad.json', b'not valid json{{{', content_type='application/json')
        response = self.client.post(
            '/api/database-backups/restore/',
            # admin_password is required: restore re-confirms the operator's
            # own password so a left-open session can't wipe the database.
            {'backup_file': bad_file, 'confirm': 'true', 'admin_password': 'pw'},
            format='multipart',
        )
        self.assertEqual(response.status_code, 400, response.content)

    def test_restore_requires_password_confirmation(self):
        """A valid session alone must not be enough to trigger a restore."""
        bad_file = SimpleUploadedFile('bad.json', b'{}', content_type='application/json')
        response = self.client.post(
            '/api/database-backups/restore/',
            {'backup_file': bad_file, 'confirm': 'true'},
            format='multipart',
        )
        self.assertEqual(response.status_code, 401, response.content)

class DriverDeletionAPITest(TestCase):
    def setUp(self):
        self.admin_user = User.objects.create_user(
            username='driveradmin',
            password='StrongPass123!',
            role='admin',
            is_staff=True,
            is_superuser=True,
        )
        self.driver_user = User.objects.create_user(
            username='driver1',
            email='driver1@example.com',
            password='StrongPass123!',
            role='driver',
        )
        self.driver = self.driver_user.driver_profile
        self.client = APIClient()
        self.client.force_authenticate(user=self.admin_user)

    def test_destroy_driver_removes_linked_user_and_profile(self):
        response = self.client.delete(f'/api/drivers/{self.driver.id}/')

        self.assertEqual(response.status_code, 204, response.content)
        self.assertFalse(User.objects.filter(id=self.driver_user.id).exists())
        self.assertFalse(self.driver.__class__.objects.filter(id=self.driver.id).exists())


class CheckpointPublicAccessTest(TestCase):
    def setUp(self):
        self.admin_user = User.objects.create_user(
            username='cpadmin',
            password='StrongPass123!',
            role='admin',
            is_staff=True,
            is_superuser=True,
        )
        self.admin_client = APIClient()
        self.admin_client.force_authenticate(user=self.admin_user)

    def test_anonymous_can_list_checkpoints_after_admin_creates_one(self):
        payload = {
            'name': 'Test Checkpoint',
            'description': 'Public test checkpoint',
            'latitude': 28.2096,
            'longitude': 83.9856,
            'is_active': True,
        }

        create_resp = self.admin_client.post('/api/checkpoints/', payload, format='json')
        self.assertIn(create_resp.status_code, (200, 201), create_resp.content)

        anon = APIClient()
        list_resp = anon.get('/api/checkpoints/')
        self.assertEqual(list_resp.status_code, 200, list_resp.content)
        data = list_resp.json()
        items = data if isinstance(data, list) else data.get('results', data)
        names = [i.get('name') for i in items]
        self.assertIn('Test Checkpoint', names)


class NotificationDedupeTest(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(
            username='notifyuser',
            password='StrongPass123!',
            role='user',
        )

    @patch('django.utils.timezone.now')
    def test_create_duplicate_notification_is_skipped(self, mock_now):
        # Freeze time so the 30s dedupe window is deterministic instead of
        # depending on how fast the two calls happen to execute.
        frozen = datetime.datetime(2026, 7, 23, 10, 0, 0, tzinfo=datetime.timezone.utc)
        mock_now.return_value = frozen

        title = 'Hello'
        message = 'Duplicate test'
        n1 = _create_notification(self.user, title, message)
        n2 = _create_notification(self.user, title, message)

        qs = Notification.objects.filter(user=self.user, title=title, message=message)
        self.assertEqual(qs.count(), 1)
        self.assertIsNotNone(n1)
        self.assertIsNone(n2)

    @patch('django.utils.timezone.now')
    def test_notification_after_dedupe_window_is_not_skipped(self, mock_now):
        # Negative case: once the 30s window has passed, a repeat of the
        # same title/message should create a second notification.
        start = datetime.datetime(2026, 7, 23, 10, 0, 0, tzinfo=datetime.timezone.utc)
        title = 'Hello'
        message = 'Duplicate test'

        mock_now.return_value = start
        n1 = _create_notification(self.user, title, message)

        mock_now.return_value = start + datetime.timedelta(seconds=31)
        n2 = _create_notification(self.user, title, message)

        qs = Notification.objects.filter(user=self.user, title=title, message=message)
        self.assertEqual(qs.count(), 2)
        self.assertIsNotNone(n1)
        self.assertIsNotNone(n2)


class WasteRequestLocationGroupingTest(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.admin_user = User.objects.create_user(
            username='requestadmin',
            password='StrongPass123!',
            role='admin',
            is_staff=True,
            is_superuser=True,
        )
        cls.user_one = User.objects.create_user(
            username='reporter1',
            password='StrongPass123!',
            role='user',
        )
        cls.user_two = User.objects.create_user(
            username='reporter2',
            password='StrongPass123!',
            role='user',
        )

    def setUp(self):
        # APIClient auth state is per-instance, so this stays in setUp
        # even though the users above are now created once per class.
        self.client = APIClient()

    def _photo(self):
        """A minimal real PNG.

        WasteRequestSerializer.validate_photo() runs validate_image_file() ->
        sanitize_image() -> compress_image(), so the payload has to be a
        genuinely decodable image, not arbitrary bytes.
        """
        import base64
        png = base64.b64decode(
            'iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8'
            'z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg=='
        )
        return SimpleUploadedFile('waste.png', png, content_type='image/png')

    def _payload(self):
        return {
            'waste_type': 'general',
            'pickup_address': 'Same Location Road 1',
            'scheduled_date': '2026-07-23T10:00:00Z',
            'description': 'Test pickup',
            'latitude': '28.209600',
            'longitude': '83.985600',
            # Creating a WasteRequest requires a photo (serializer rejects a
            # photo-less create with 400), so this test must upload one even
            # though it is only asserting same-location grouping.
            'photo': self._photo(),
        }

    def test_same_location_requests_are_registered_and_completed_together(self):
        # The ML gatekeeper runs synchronously on create and would reject a
        # 1x1 test PNG as "not waste". The classifier is not what this test
        # covers (same-location grouping is), so stub it out.
        ml_ok = {
            'is_waste': True,
            'category': 'general',
            'confidence': 0.99,
            'severity': 'low',
            'needs_manual_review': False,
        }
        with patch('ml_models.waste_classifier.inference.predict_waste', return_value=ml_ok):
            self.client.force_authenticate(user=self.user_one)
            # multipart, not json: the payload now carries an uploaded file.
            first_response = self.client.post('/api/waste-requests/', self._payload(), format='multipart')
            self.assertEqual(first_response.status_code, 201, first_response.content)

            self.client.force_authenticate(user=self.user_two)
            second_response = self.client.post('/api/waste-requests/', self._payload(), format='multipart')
            self.assertEqual(second_response.status_code, 201, second_response.content)
        self.assertEqual(WasteRequest.objects.count(), 2)

        request_obj = WasteRequest.objects.order_by('id').first()
        self.assertIsNotNone(request_obj)

        self.client.force_authenticate(user=self.admin_user)
        complete_response = self.client.patch(
            f'/api/waste-requests/{request_obj.id}/update_status/',
            {'status': 'completed'},
            format='json',
        )
        self.assertEqual(complete_response.status_code, 200, complete_response.content)

        request_obj.refresh_from_db()
        self.assertEqual(request_obj.status, 'completed')
        self.assertIsNotNone(request_obj.completed_at)

        sibling_request = WasteRequest.objects.exclude(id=request_obj.id).get()
        sibling_request.refresh_from_db()
        self.assertEqual(sibling_request.status, 'completed')
        self.assertIsNotNone(sibling_request.completed_at)

        notifications = Notification.objects.filter(title='Report Completed')
        self.assertEqual(notifications.count(), 2)
        self.assertSetEqual(set(notifications.values_list('user_id', flat=True)), {self.user_one.id, self.user_two.id})


    def test_assign_driver_applies_to_same_location_siblings(self):
        driver_user = User.objects.create_user(
            username='route-driver',
            password='StrongPass123!',
            role='driver',
        )
        driver = driver_user.driver_profile

        first_request = WasteRequest.objects.create(
            user=self.user_one,
            waste_type='general',
            status='pending',
            description='Test pickup',
            pickup_address='Same Location Road 2',
            latitude='28.209600',
            longitude='83.985600',
            scheduled_date='2026-07-23T10:00:00Z',
        )
        second_request = WasteRequest.objects.create(
            user=self.user_two,
            waste_type='general',
            status='pending',
            description='Test pickup',
            pickup_address='Same Location Road 2 nearby',
            latitude='28.209628',
            longitude='83.985598',
            scheduled_date='2026-07-23T11:00:00Z',
        )

        self.client.force_authenticate(user=self.admin_user)
        response = self.client.patch(
            f'/api/waste-requests/{first_request.id}/assign_driver/',
            {'driver_id': driver.id},
            format='json',
        )
        self.assertEqual(response.status_code, 200, response.content)

        first_request.refresh_from_db()
        second_request.refresh_from_db()
        self.assertEqual(first_request.status, 'assigned')
        self.assertEqual(second_request.status, 'assigned')
        self.assertEqual(first_request.driver_id, driver.id)
        self.assertEqual(second_request.driver_id, driver.id)

    def test_far_away_request_is_not_grouped_with_siblings(self):
        # Negative case: a request roughly 500m+ away should NOT be pulled
        # into the same completion/assignment group. Adjust the offset if
        # your grouping radius differs from what's assumed here.
        driver_user = User.objects.create_user(
            username='route-driver-2',
            password='StrongPass123!',
            role='driver',
        )
        driver = driver_user.driver_profile

        near_request = WasteRequest.objects.create(
            user=self.user_one,
            waste_type='general',
            status='pending',
            description='Test pickup',
            pickup_address='Same Location Road 3',
            latitude='28.209600',
            longitude='83.985600',
            scheduled_date='2026-07-23T10:00:00Z',
        )
        far_request = WasteRequest.objects.create(
            user=self.user_two,
            waste_type='general',
            status='pending',
            description='Test pickup, far away',
            pickup_address='Distant Road',
            latitude='28.215000',
            longitude='83.992000',
            scheduled_date='2026-07-23T11:00:00Z',
        )

        self.client.force_authenticate(user=self.admin_user)
        response = self.client.patch(
            f'/api/waste-requests/{near_request.id}/assign_driver/',
            {'driver_id': driver.id},
            format='json',
        )
        self.assertEqual(response.status_code, 200, response.content)

        near_request.refresh_from_db()
        far_request.refresh_from_db()
        self.assertEqual(near_request.status, 'assigned')
        self.assertEqual(far_request.status, 'pending')
        self.assertIsNone(far_request.driver_id)


class NotificationDeletionAPITest(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(
            username='notif_user',
            password='StrongPass123!',
            role='user',
        )
        self.client = APIClient()
        self.client.force_authenticate(user=self.user)
        self.n1 = Notification.objects.create(user=self.user, title='N1', message='M1')
        self.n2 = Notification.objects.create(user=self.user, title='N2', message='M2')

    def test_delete_single_notification(self):
        response = self.client.delete(f'/api/notifications/{self.n1.id}/')
        self.assertEqual(response.status_code, 204)
        self.assertFalse(Notification.objects.filter(id=self.n1.id).exists())
        self.assertTrue(Notification.objects.filter(id=self.n2.id).exists())

    def test_clear_all_notifications(self):
        response = self.client.post('/api/notifications/clear_all/')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(Notification.objects.filter(user=self.user).count(), 0)


class AdminLogDeletionAPITest(TestCase):
    def setUp(self):
        self.admin = User.objects.create_user(
            username='log_admin',
            password='StrongPass123!',
            role='admin',
            is_staff=True,
            is_superadmin=True,
        )
        self.client = APIClient()
        self.client.force_authenticate(user=self.admin)
        from .models import AdminLog
        self.l1 = AdminLog.objects.create(admin_user=self.admin, action='create', content_type='Checkpoint', object_description='Created 1')
        self.l2 = AdminLog.objects.create(admin_user=self.admin, action='update', content_type='Checkpoint', object_description='Updated 2')
        self.l3 = AdminLog.objects.create(admin_user=self.admin, action='delete', content_type='Checkpoint', object_description='Deleted 3')

    def test_delete_single_admin_log(self):
        from .models import AdminLog
        response = self.client.delete(f'/api/admin-logs/{self.l1.id}/')
        self.assertEqual(response.status_code, 204)
        self.assertFalse(AdminLog.objects.filter(id=self.l1.id).exists())
        self.assertTrue(AdminLog.objects.filter(id=self.l2.id).exists())

    def test_bulk_delete_admin_logs(self):
        from .models import AdminLog
        response = self.client.post('/api/admin-logs/bulk_delete/', {'ids': [self.l1.id, self.l2.id]}, format='json')
        self.assertEqual(response.status_code, 200)
        self.assertFalse(AdminLog.objects.filter(id__in=[self.l1.id, self.l2.id]).exists())
        self.assertTrue(AdminLog.objects.filter(id=self.l3.id).exists())

    def test_clear_all_admin_logs(self):
        from .models import AdminLog
        response = self.client.post('/api/admin-logs/clear_all/')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(AdminLog.objects.count(), 0)


class SystemSettingsBrandingAPITest(TestCase):
    def setUp(self):
        self.admin = User.objects.create_user(
            username='branding_admin',
            password='StrongPass123!',
            role='admin',
            is_staff=True,
            is_superadmin=True,
        )
        self.client = APIClient()
        self.client.force_authenticate(user=self.admin)

    def test_save_and_get_branding(self):
        payload = {
            'site_name': 'Pokhara Safha Sahar',
            'site_tagline': 'Smart Municipal Waste System',
            'contact_email': 'contact@pokhara.gov.np',
            'contact_phone': '061-520000',
        }
        save_resp = self.client.post('/api/system-settings/save_branding/', payload, format='multipart')
        self.assertEqual(save_resp.status_code, 200)
        self.assertEqual(save_resp.json()['data']['site_name'], 'Pokhara Safha Sahar')

        get_resp = self.client.get('/api/system-settings/get_branding/')
        self.assertEqual(get_resp.status_code, 200)
        self.assertEqual(get_resp.json()['site_name'], 'Pokhara Safha Sahar')


class DriverScheduleRecurrenceTests(APITestCase):
    """GET /api/drivers/me/schedule/ recurring-schedule expansion.

    The endpoint renders ONE week at a time, so daily/weekly/biweekly/monthly
    have to be decided against a stable anchor. A previous monthly rule
    compared the requested day's month AND year with the schedule's creation
    month, so a "monthly" collection only ever appeared in the month it was
    created and then never again.
    """

    URL = '/api/drivers/me/schedule/'

    def setUp(self):
        self.driver_user = User.objects.create_user(
            username='sched-driver', password='StrongPass123!', role='driver',
        )
        self.driver = self.driver_user.driver_profile
        self.client.force_authenticate(user=self.driver_user)

    def _make_schedule(self, frequency, day_of_week, created_at, start_time='07:00:00'):
        schedule = Schedule.objects.create(
            zone_name='Zone A',
            driver=self.driver,
            frequency=frequency,
            day_of_week=day_of_week,
            start_time=start_time,
            is_active=True,
        )
        # created_at is auto_now_add, so it ignores the constructor value and
        # the recurrence anchor would always be "now". Force it afterwards.
        Schedule.objects.filter(pk=schedule.pk).update(created_at=created_at)
        schedule.refresh_from_db()
        return schedule

    def _occurrences(self, week_param):
        response = self.client.get(self.URL, {'week': week_param})
        self.assertEqual(response.status_code, 200, response.content)
        body = response.data
        items = body['schedules'] if isinstance(body, dict) and 'schedules' in body else body
        return sorted(
            d['date'] for d in items
            if d.get('type') == 'schedule'
        )

    def test_monthly_recurs_in_later_months(self):
        # Anchor: 2026-01-13 is a Tuesday (day_of_week == 1).
        self._make_schedule('monthly', 1, datetime.datetime(2026, 1, 13, 9, 0))

        # Week of 2026-01-12 (Mon) contains the anchor itself.
        self.assertIn('2026-01-13', self._occurrences('2026-W03'))
        # The whole point: it must ALSO appear in later months.
        self.assertIn('2026-02-10', self._occurrences('2026-W07'))
        self.assertIn('2026-03-10', self._occurrences('2026-W11'))
        self.assertIn('2026-04-14', self._occurrences('2026-W16'))

    def test_monthly_appears_exactly_once_per_month(self):
        self._make_schedule('monthly', 1, datetime.datetime(2026, 1, 13, 9, 0))
        for week in ('2026-W03', '2026-W07', '2026-W11', '2026-W16', '2026-W20'):
            self.assertEqual(
                len(self._occurrences(week)), 1,
                f'week {week} should contain exactly one monthly occurrence',
            )

    def test_weekly_and_biweekly_use_whole_week_parity(self):
        self._make_schedule('biweekly', 2, datetime.datetime(2026, 1, 14, 9, 0))  # Wed
        # W03 (Jan 12-18) contains the anchor: runs.
        self.assertIn('2026-01-14', self._occurrences('2026-W03'))
        # W04 is exactly one week later: parity says skip.
        self.assertEqual(self._occurrences('2026-W04'), [])
        # W05 is two weeks later: runs again.
        self.assertIn('2026-01-28', self._occurrences('2026-W05'))
        # W06 is three weeks later: skip.
        self.assertEqual(self._occurrences('2026-W06'), [])

    def test_daily_covers_every_day_of_the_week(self):
        self._make_schedule('daily', None, datetime.datetime(2026, 1, 13, 9, 0))
        self.assertEqual(len(self._occurrences('2026-W03')), 7)
