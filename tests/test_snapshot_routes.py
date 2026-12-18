import os
import unittest

os.environ.setdefault("DATABASE_URL", "sqlite://")

from src.routers import analytics, cameras


class SnapshotRouteContractTests(unittest.TestCase):
    def test_detection_download_routes_use_analytics_prefix(self):
        analytics_paths = {route.path for route in analytics.router.routes}
        self.assertIn("/admin/analytics/detections/{detection_run_id}/snapshot", analytics_paths)
        self.assertIn("/admin/analytics/detections/{detection_run_id}/labels", analytics_paths)

    def test_camera_snapshot_route_is_registered(self):
        camera_paths = {route.path for route in cameras.router.routes}
        self.assertIn("/cameras/{camera_id}/snapshot", camera_paths)
