from collections import defaultdict
from dataclasses import dataclass
import json
import shapely
from shapely.geometry import shape
from shapely.geometry.base import BaseGeometry
from hashlib import sha256

from .mailgun import send_message
from .redis import get_redis

from .log import make_logger

logger = make_logger(__name__)


@dataclass
class Features:
    points: list[BaseGeometry]
    polygons: list[BaseGeometry]


@dataclass
class EndpointHandler:
    mapper: any
    handler: any


@dataclass
class Warning:
    id: str
    name: str
    title: str
    parishes: list[str]


def read_parish_boundaries():
    with open("data/parish_boundaries.json") as fd:
        data = json.load(fd)

    parishes = {}
    for feature in data["features"]:
        name = feature["properties"]["parish"]
        parishes[name] = shape(feature)

    return parishes


def find_features(geo_source):
    if geo_source.get("type") != "FeatureCollection":
        logger.warning("geo_source found without FeatureCollection")
        return Features([], [])

    points = []
    polygons = []

    for feature in geo_source.get("features", []):
        if "geometry" not in feature:
            logger.warning("feature found without geometry")
            continue

        geometry = feature["geometry"]
        if "type" not in geometry:
            logger.warning("geometry found without type")
            continue
        typ = geometry["type"]
        if typ == "Point":
            points.append(shape(geometry))
        elif typ == "Polygon":
            polygons.append(shape(geometry))
        elif typ == "LineString":
            polygons.append(shape(geometry))
        elif typ == "MultiPolygon":
            polygons.append(shape(geometry))
        else:
            logger.warning(
                "feature found in collection with unknown type {}".format(typ)
            )
    return Features(points, polygons)


def affected_parishes(parish_boundaries, features: Features):
    parishes = []

    for parish, boundary in parish_boundaries.items():
        match = False
        for polygon in features.polygons:
            if shapely.area(shapely.intersection(boundary, polygon)) > 0:
                match = True
                break
        for point in features.points:
            if shapely.within(point, boundary):
                match = True
                break
        if match:
            parishes.append(parish)
    return parishes


def map_warnings(parish_boundaries, warning):
    missing = [k for k in ("geo-source", "id", "name", "title") if k not in warning]
    if missing:
        logger.warning("warning missing required keys: {}".format(missing))
        return None
    features = find_features(warning["geo-source"])
    parishes = affected_parishes(parish_boundaries, features)
    return Warning(warning["id"], warning["name"], warning["title"], parishes)


def handle_warnings(messages, state: dict[str, Warning]):
    for warning in state.values():
        if warning is None:
            continue
        msg = "{} - {}\nhttps://www.emergency.wa.gov.au/warnings/{}".format(
            warning.name, warning.title, warning.id
        )
        for parish in warning.parishes:
            messages.add_message(parish, msg)


class ParishMessages:
    def __init__(self):
        self._messages = defaultdict(list)

    def add_message(self, parish, text):
        self._messages[parish].append(text)

    def dispatch(self, subscriptions):
        redis_client = get_redis()

        # exclude messages we've already sent, then assign messages
        # to users, then turn those into emails that we send
        user_parish_messages = defaultdict(lambda: defaultdict(list))

        def get_message_key(*args):
            return sha256(":".join(args).encode("utf8")).hexdigest()

        for parish, messages in sorted(self._messages.items()):
            if parish not in subscriptions:
                debug_key = get_message_key(parish, repr(messages))
                if debug_key not in redis_client:
                    logger.debug(
                        "{} not subscribed – message not routed: {}".format(
                            parish, messages
                        )
                    )
                redis_client.set(debug_key, 1)
                continue
            subs = subscriptions[parish]
            for message in messages:
                for user in subs:
                    user_parish_messages[user][parish].append(message)

        # send the emails
        for user, parish_messages in user_parish_messages.items():
            keys = []
            lines = []
            parishes = set()

            for parish, messages in parish_messages.items():
                parishes.add(parish)
                parish_lines = []
                for message in messages:
                    message_key = get_message_key(user, parish, message)
                    keys.append(message_key)
                    if message_key in redis_client:
                        continue
                    parish_lines.append(message)
                    parish_lines.append("")
                if parish_lines:
                    lines.append("{}:".format(parish))
                    lines += parish_lines

            if lines:
                try:
                    send_message(
                        user,
                        "\n".join(lines),
                        "Emergency warning: {}".format("; ".join(sorted(parishes))),
                    )
                except Exception:
                    # don't mark these as sent, so that they're tried again on the next
                    # run, and carry on so one failure doesn't hold up everyone else
                    logger.exception("unable to send email to {}".format(user))
                    continue

            for key in keys:
                redis_client.set(key, 1)


handlers = {"warnings": EndpointHandler(map_warnings, handle_warnings)}


def determine_events(state):
    from sqlalchemy import select
    from sqlalchemy.orm import Session

    from .db import Parish, engine

    parish_boundaries = {}
    with Session(engine) as session:
        for parish in session.execute(select(Parish)).scalars():
            parish_boundaries[parish.name] = shape(parish.geojson)

    endpoint_to_key = {"total-fire-bans": "totalFireBans"}

    messages = ParishMessages()

    for endpoint, handler in handlers.items():

        def dictify(endpoint_data):
            return {
                t["id"]: handler.mapper(parish_boundaries, t) for t in endpoint_data
            }

        key = endpoint_to_key.get(endpoint, endpoint)
        if endpoint not in state:
            logger.warning("state missing endpoint: {}".format(endpoint))
            continue
        if key not in state[endpoint]:
            logger.warning("state[{}] missing key: {}".format(endpoint, key))
            continue
        endpoint_state = dictify(state[endpoint][key])
        handler.handler(messages, endpoint_state)

    return messages
