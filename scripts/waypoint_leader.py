#!/usr/bin/env python3
"""Fly a Crazyflie along waypoints from a YAML file using the crazyswarm2
high-level services: takeoff -> go_to (one per waypoint) -> land.

The flight speed is set by choosing the go_to duration as
    duration = distance_to_waypoint / velocity,
so the drone moves at (approximately) the velocity given in the YAML file.
The height is fixed for the whole flight.

YAML format (see config/leader_path.yaml):

    velocity: 0.1          # m/s
    height: 1.0            # m
    takeoff_duration: 2.0  # s  (optional, default 2.0)
    land_duration: 3.0     # s  (optional, default 3.0)
    yaw: 0.0               # deg (optional, default 0.0)
    points:                # x, y in the world frame [m]
      - [-1.5, -1.5]
      - [ 1.5, -1.5]
      - [ 1.5,  1.5]

Usage:
    ros2 run cf_leader waypoint_leader --ros-args \
        -p path_file:=/path/to/leader_path.yaml \
        -p cf_name:=cf_1 -p wait:=true -p wait_time:=2.0
"""

import math
import time

import rclpy
import yaml
from builtin_interfaces.msg import Duration
from crazyflie_interfaces.srv import GoTo, Land, Takeoff
from geometry_msgs.msg import Point
from rclpy.node import Node


class WaypointLeader(Node):

    def __init__(self):
        super().__init__('waypoint_leader')

        # ---- parameters -------------------------------------------------
        self.declare_parameter('path_file', '')
        self.declare_parameter('cf_name', 'cf_1')
        self.declare_parameter('wait', False)
        self.declare_parameter('wait_time', 0.0)   # seconds at each point
        self.declare_parameter('land_at_end', True)
        self.declare_parameter('min_duration', 1.0)  # s, floor for very short legs

        path_file = self.get_parameter('path_file').value
        self.cf = self.get_parameter('cf_name').value
        self.wait = self.get_parameter('wait').value
        self.wait_time = float(self.get_parameter('wait_time').value)
        self.land_at_end = self.get_parameter('land_at_end').value
        self.min_duration = float(self.get_parameter('min_duration').value)

        if not path_file:
            raise RuntimeError('parameter path_file is required')

        # ---- YAML ---------------------------------------------------------
        with open(path_file, 'r') as f:
            cfg = yaml.safe_load(f)

        self.velocity = float(cfg['velocity'])
        self.height = float(cfg['height'])
        self.takeoff_duration = float(cfg.get('takeoff_duration', 2.0))
        self.land_duration = float(cfg.get('land_duration', 3.0))
        self.yaw = float(cfg.get('yaw', 0.0))
        self.points = [(float(p[0]), float(p[1])) for p in cfg['points']]

        if self.velocity <= 0.0:
            raise RuntimeError('velocity must be > 0')
        if not self.points:
            raise RuntimeError('points list is empty')

        self.get_logger().info(
            f'{self.cf}: {len(self.points)} waypoints, v = {self.velocity} m/s, '
            f'z = {self.height} m, wait = {self.wait} ({self.wait_time} s)')

        # ---- service clients --------------------------------------------
        self.takeoff_cli = self.create_client(Takeoff, f'/{self.cf}/takeoff')
        self.goto_cli = self.create_client(GoTo, f'/{self.cf}/go_to')
        self.land_cli = self.create_client(Land, f'/{self.cf}/land')

        for cli in (self.takeoff_cli, self.goto_cli, self.land_cli):
            while not cli.wait_for_service(timeout_sec=2.0):
                self.get_logger().info(f'waiting for {cli.srv_name} ...')

    # ---- helpers ---------------------------------------------------------
    @staticmethod
    def _duration(seconds: float) -> Duration:
        d = Duration()
        d.sec = int(seconds)
        d.nanosec = int((seconds - d.sec) * 1e9)
        return d

    def _call(self, cli, req):
        future = cli.call_async(req)
        rclpy.spin_until_future_complete(self, future)
        if future.result() is None:
            raise RuntimeError(f'{cli.srv_name} failed: {future.exception()}')
        return future.result()

    def _sleep(self, seconds: float):
        """Sleep while keeping the node alive (so Ctrl+C still works)."""
        end = time.monotonic() + seconds
        while rclpy.ok() and time.monotonic() < end:
            rclpy.spin_once(self, timeout_sec=0.1)

    # ---- flight ----------------------------------------------------------
    def takeoff(self):
        req = Takeoff.Request()
        req.group_mask = 0
        req.height = self.height
        req.duration = self._duration(self.takeoff_duration)
        self.get_logger().info(f'takeoff to {self.height:.2f} m')
        self._call(self.takeoff_cli, req)
        self._sleep(self.takeoff_duration + 1.0)

    def go_to(self, x: float, y: float, duration: float):
        req = GoTo.Request()
        req.group_mask = 0
        req.relative = False
        req.goal = Point(x=x, y=y, z=self.height)
        req.yaw = self.yaw
        req.duration = self._duration(duration)
        self._call(self.goto_cli, req)
        self._sleep(duration)

    def land(self):
        req = Land.Request()
        req.group_mask = 0
        req.height = 0.02
        req.duration = self._duration(self.land_duration)
        self.get_logger().info('land')
        self._call(self.land_cli, req)
        self._sleep(self.land_duration + 1.0)

    def fly(self):
        self.takeoff()

        # The drone takes off at its current (x, y): the first leg starts
        # from there. We do not know it without subscribing to the pose, so
        # the first leg uses the distance from the first to the second point
        # as a conservative estimate; later legs are exact.
        prev = None
        for i, (x, y) in enumerate(self.points):
            if prev is None:
                nxt = self.points[1] if len(self.points) > 1 else (x, y)
                dist = math.hypot(nxt[0] - x, nxt[1] - y)
            else:
                dist = math.hypot(x - prev[0], y - prev[1])
            duration = max(dist / self.velocity, self.min_duration)

            self.get_logger().info(
                f'waypoint {i + 1}/{len(self.points)}: ({x:.2f}, {y:.2f}) '
                f'in {duration:.1f} s')
            self.go_to(x, y, duration)
            prev = (x, y)

            if self.wait and self.wait_time > 0.0 and rclpy.ok():
                self.get_logger().info(f'waiting {self.wait_time:.1f} s')
                self._sleep(self.wait_time)

        if self.land_at_end:
            self.land()
        self.get_logger().info('path finished')


def main(args=None):
    rclpy.init(args=args)
    node = None
    try:
        node = WaypointLeader()
        node.fly()
    except KeyboardInterrupt:
        if node is not None:
            node.get_logger().warn('interrupted: landing')
            try:
                node.land()
            except Exception:
                pass
    finally:
        if node is not None:
            node.destroy_node()
        if rclpy.ok():
            rclpy.shutdown()


if __name__ == '__main__':
    main()
