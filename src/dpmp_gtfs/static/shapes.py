"""Road geometry for trips, routed against OpenStreetMap.

The API gives stop coordinates but no route geometry, so without this every
consumer draws vehicles cutting straight across blocks and rivers. Valhalla
turns each stop sequence into a line that follows real streets.

Two things make this cheap enough to run on every rebuild:

* **Trips share geometry.** 2,728 trips collapse into 218 distinct stop
  sequences, so that is 218 routing calls rather than one per trip.
* **Results are cached by stop sequence.** Timetables change far more often
  than routes do, so a normal nightly rebuild issues no requests at all.

Valhalla's ``bus`` costing is used rather than plain driving: it honours
bus-only lanes and turn restrictions that apply to service vehicles. It is
also the closest available model for trolleybuses, which have no costing of
their own.

Geometry is never required. If the router is unreachable the feed is built
without ``shapes.txt`` -- degraded, but valid and still useful.
"""

import hashlib
import json
import logging
import math
import time
from itertools import pairwise
from pathlib import Path

import httpx
import polyline

from dpmp_gtfs.exceptions import RoutingError
from dpmp_gtfs.types import LatLon, StopSequence, TripGeometry

logger = logging.getLogger(__name__)

VALHALLA_URL = "https://valhalla1.openstreetmap.de/route"
EARTH_RADIUS_M = 6371000.0

MAX_LOCATIONS = 10
"""What the community instance accepts in one request, measured in November 2026
("Exceeded max locations: 10"). A longer sequence goes as several requests that
share a stop, so its legs still map one-to-one onto the gaps between stops."""

DETOUR_FACTOR = 2.0
DETOUR_SLACK_M = 300.0
"""A leg longer than twice the straight line between its stops plus this is
taken for a detour. In Pardubice they come from one-way streets that buses and
trolleybuses may take both ways (``oneway:bus=no``, ``oneway:psv=no``), which
the ``bus`` costing does not honour: Náměstí Republiky -> Masarykovo nám. came
out as a 3.2 km loop round the centre instead of 0.8 km along Sukova třída."""

REPAIR_GAIN = 0.7
"""A leg routed again with one-ways ignored replaces the detour only when it is
at most this share of its length, so a real long way round stays as it is."""


def build_shapes(
    sequences: dict[StopSequence, list[LatLon]],
    cache: ShapeCache,
    router: ValhallaRouter | None = None,
) -> dict[StopSequence, TripGeometry]:
    """Route every stop sequence, reusing cached geometry where possible.

    Sequences that cannot be routed are simply left out; their trips end up
    without a ``shape_id``, which GTFS permits.
    """
    router = router or ValhallaRouter()
    shapes: dict[StopSequence, TripGeometry] = {}
    keys = {seq: shape_id_for(seq) for seq in sequences}

    if missing := [seq for seq in sequences if cache.get(keys[seq]) is None]:
        logger.info(
            "routing %d new shapes (%d cached)", len(missing), len(sequences) - len(missing)
        )

    failures = 0
    # Legs routed again, by their two stops: many sequences share the same
    # detour, and each is asked for once.
    rerouted: dict[tuple[LatLon, LatLon], tuple[str, float] | None] = {}

    for sequence, coordinates in sequences.items():
        key = keys[sequence]
        cached = cache.get(key)

        if cached is None:
            try:
                legs, lengths = router.get_route_geometry(coordinates)
            except RoutingError as exc:
                failures += 1
                logger.warning("could not route shape %s: %s", key, exc)
                continue
            cache.put(key, legs, lengths)
        else:
            legs, lengths = cached

        if not cache.is_repaired(key):
            legs, lengths, complete = repair_detours(coordinates, legs, lengths, router, rerouted)
            cache.put(key, legs, lengths, repaired=complete)

        try:
            shapes[sequence] = assemble_shape(key, legs, lengths)
        except (RoutingError, ValueError) as exc:
            failures += 1
            logger.warning("could not assemble shape %s: %s", key, exc)

    if pruned := cache.prune(set(keys.values())):
        logger.info("dropped %d shapes no longer used by any trip", pruned)

    cache.save()

    if failures:
        logger.warning("%d of %d shapes unavailable", failures, len(sequences))

    logger.info("built %d shapes covering %d stop sequences", len(shapes), len(sequences))
    return shapes


def repair_detours(
    coordinates: list[LatLon],
    legs: list[str],
    lengths: list[float],
    router: ValhallaRouter,
    rerouted: dict[tuple[LatLon, LatLon], tuple[str, float] | None],
) -> tuple[list[str], list[float], bool]:
    """Route each detour leg again with one-way streets ignored.

    Only legs far longer than the straight line between their stops are asked
    for again, one stop pair at a time, and the new way is kept only when it is
    much shorter. ``rerouted`` remembers the answers by stop pair across
    sequences. Gives the legs, their lengths, and whether every detour got an
    answer; when the router fails the old leg stays and the shape is tried
    again on the next build.
    """
    legs, lengths = list(legs), list(lengths)
    complete = True

    for index, (start, end) in enumerate(pairwise(coordinates)):
        straight = _step_lengths([start, end])[0]
        if lengths[index] <= DETOUR_FACTOR * straight + DETOUR_SLACK_M:
            continue
        pair = (start, end)
        if pair not in rerouted:
            try:
                (leg,), (length,) = router.get_route_geometry([start, end], ignore_oneways=True)
            except RoutingError as exc:
                logger.warning("could not route a detour again: %s", exc)
                complete = False
                continue
            rerouted[pair] = (leg, length) if length <= REPAIR_GAIN * lengths[index] else None
            if rerouted[pair]:
                logger.info(
                    "detour of %.0f m between stops %.0f m apart replaced by %.0f m",
                    lengths[index],
                    straight,
                    length,
                )
        if better := rerouted[pair]:
            legs[index], lengths[index] = better

    return legs, lengths, complete


class ValhallaRouter:
    """Minimal Valhalla client.

    Deliberately polite: this points at a community-run OSM instance by
    default, so requests are serialised with a delay and only ever issued for
    sequences missing from the cache.
    """

    def __init__(
        self,
        url: str = VALHALLA_URL,
        user_agent: str = "dpmp-to-gtfsr/0.1 (+https://github.com/xaralis/dpmp-to-gtfsr)",
        timeout: float = 60.0,
        delay: float = 1.0,
    ) -> None:
        self.url = url
        self.user_agent = user_agent
        self.timeout = timeout
        self.delay = delay

    def get_route_geometry(
        self, coordinates: list[LatLon], ignore_oneways: bool = False
    ) -> tuple[list[str], list[float]]:
        """Route through every coordinate in order.

        Returns each leg's encoded geometry and its length in metres. Legs map
        one-to-one onto the gaps between stops, which is what makes exact
        per-stop distances possible. ``ignore_oneways`` lets the route take
        one-way streets both ways, for the detours :func:`repair_detours` mends.
        """
        if len(coordinates) < 2:
            raise RoutingError("a shape needs at least two stops")

        legs: list[str] = []
        lengths: list[float] = []
        step = MAX_LOCATIONS - 1
        for start in range(0, len(coordinates) - 1, step):
            part_legs, part_lengths = self._route(
                coordinates[start : start + MAX_LOCATIONS], ignore_oneways
            )
            legs.extend(part_legs)
            lengths.extend(part_lengths)
        return legs, lengths

    def _route(
        self, coordinates: list[LatLon], ignore_oneways: bool = False
    ) -> tuple[list[str], list[float]]:
        """One request's worth of :meth:`get_route_geometry`."""
        payload: dict[str, object] = {
            "locations": [{"lat": lat, "lon": lon, "type": "break"} for lat, lon in coordinates],
            "costing": "bus",
            "directions_options": {"units": "kilometers"},
        }
        if ignore_oneways:
            payload["costing_options"] = {"bus": {"ignore_oneways": True}}

        # The pause applies however the request turns out. It used to sit on
        # the success path only, which meant a router answering 429 or 5xx --
        # exactly when it is under strain -- got the next of hundreds of requests
        # with no pause at all.
        try:
            try:
                response = httpx.post(
                    self.url,
                    json=payload,
                    headers={"User-Agent": self.user_agent},
                    timeout=self.timeout,
                )
                response.raise_for_status()
                body = response.json()
            except (httpx.HTTPError, json.JSONDecodeError) as exc:
                raise RoutingError(f"router unreachable: {exc!r}") from exc

            legs = body.get("trip", {}).get("legs")
            if not legs:
                raise RoutingError(
                    f"router returned no route: {body.get('trip', {}).get('status')}"
                )
            if len(legs) != len(coordinates) - 1:
                raise RoutingError(f"expected {len(coordinates) - 1} legs, got {len(legs)}")

            return (
                [leg["shape"] for leg in legs],
                [leg["summary"]["length"] * 1000.0 for leg in legs],
            )
        finally:
            if self.delay:
                time.sleep(self.delay)


class ShapeCache:
    """Routed geometry, keyed by stop sequence.

    Stored as the router's own encoded polylines, which keeps the file about
    an order of magnitude smaller than expanded coordinates.
    """

    def __init__(self, path: Path) -> None:
        self.path = path
        self._entries: dict[str, dict[str, list[str] | list[float] | bool]] = {}
        self._load()

    def _load(self) -> None:
        if not self.path.exists():
            return
        try:
            self._entries = json.loads(self.path.read_text(encoding="utf8"))
            logger.info("loaded %d cached shapes", len(self._entries))
        except json.JSONDecodeError, OSError:
            # A corrupt cache costs routing time, never correctness.
            logger.warning("could not read shape cache at %s, starting empty", self.path)
            self._entries = {}

    def is_repaired(self, key: str) -> bool:
        """Whether the detours of a cached sequence were already looked at."""
        return bool(self._entries.get(key, {}).get("repaired"))

    def get(self, key: str) -> tuple[list[str], list[float]] | None:
        entry = self._entries.get(key)
        if entry is None:
            return None
        return list(entry["legs"]), list(entry["lengths"])  # type: ignore[arg-type]

    def put(self, key: str, legs: list[str], lengths: list[float], repaired: bool = False) -> None:
        entry: dict[str, list[str] | list[float] | bool] = {"legs": legs, "lengths": lengths}
        if repaired:
            entry["repaired"] = True
        self._entries[key] = entry

    def prune(self, live_keys: set[str]) -> int:
        """Forget sequences no timetable uses any more."""
        stale = set(self._entries) - live_keys
        for key in stale:
            del self._entries[key]
        return len(stale)

    def save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_text(json.dumps(self._entries, sort_keys=True), encoding="utf8")


def assemble_shape(shape_id: str, legs: list[str], lengths: list[float]) -> TripGeometry:
    """Stitch routed legs into one shape with cumulative distances.

    Each leg spans one gap between stops, so stop distances are just the
    running total of leg lengths -- taken from the router, not re-derived, so
    they cannot drift over a long route.

    Within a leg the router reports only a total, so its length is spread
    across its points in proportion to straight-line spacing. Over a few
    hundred metres of road that is well inside the precision anything uses
    ``shape_dist_traveled`` for.
    """
    points: list[LatLon] = []
    point_distances: list[float] = []
    stop_distances: list[float] = [0.0]

    for index, (encoded, leg_length) in enumerate(zip(legs, lengths, strict=True)):
        # Valhalla encodes at six decimal places rather than the usual five.
        leg_points: list[LatLon] = polyline.decode(encoded, precision=6)
        if len(leg_points) < 2:
            raise RoutingError(f"leg {index} of {shape_id} has no usable geometry")

        start_distance = stop_distances[-1]
        steps = _step_lengths(leg_points)
        total_step = sum(steps)

        # The first point of every leg after the first repeats the previous
        # leg's last point; emitting it again would put a zero-length step at
        # every stop.
        if index == 0:
            points.append(leg_points[0])
            point_distances.append(start_distance)

        travelled = 0.0
        for point, step in zip(leg_points[1:], steps, strict=True):
            travelled += step
            # The router occasionally repeats a coordinate. Keeping it would
            # emit two shape points at the same place and distance, which
            # consumers flag as degenerate geometry.
            if points and point == points[-1]:
                continue
            fraction = travelled / total_step if total_step else 1.0
            points.append(point)
            point_distances.append(start_distance + leg_length * fraction)

        # Pin the leg's end exactly to the router's figure. A leg whose points
        # all collapsed into the previous one leaves nothing to pin, but its
        # length still counts towards the next stop.
        end_distance = start_distance + leg_length
        if point_distances:
            point_distances[-1] = end_distance
        stop_distances.append(end_distance)

    return TripGeometry(
        shape_id=shape_id,
        points=tuple(points),
        point_distances=tuple(point_distances),
        stop_distances=tuple(stop_distances),
    )


def shape_id_for(sequence: StopSequence) -> str:
    """A stable id derived from the stop sequence itself.

    Deriving it from content rather than position means adding a line does not
    renumber every other shape, so ids stay comparable between feed versions.
    """
    digest = hashlib.sha256("\x00".join(sequence).encode()).hexdigest()
    return f"shp_{digest[:12]}"


def _step_lengths(points: list[LatLon]) -> list[float]:
    """Straight-line distance between consecutive points, in metres.

    An equirectangular approximation is plenty at city scale, and it avoids a
    geodesy dependency for something only used to spread a leg's length across
    its own points.
    """
    steps = []

    for (lat1, lon1), (lat2, lon2) in pairwise(points):
        mean_lat = math.radians((lat1 + lat2) / 2)
        dx = math.radians(lon2 - lon1) * math.cos(mean_lat)
        dy = math.radians(lat2 - lat1)
        steps.append(math.hypot(dx, dy) * EARTH_RADIUS_M)

    return steps
