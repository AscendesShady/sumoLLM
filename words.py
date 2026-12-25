"""Numbers into words, in one place: what every decider reads. A model reads a number but judges it its own way (is 96 m
near? is 0.8 busy?), so the judgement is made here, by fixed bands, the same for every model, and the sentence says what
the band means. The numbers themselves stay in a request's telemetry (decisions.jsonl). The bands are knobs.

It builds on road_words.py, ACMS's own (an unchanged copy), and keeps its band for a road that blocks the way."""

import road_words
from road_words import LONG_SHARE, SIGNAL_WORDS


def band(value, bands, above):
    """The words of the first band whose limit is over value, else above."""
    return next((words for limit, words in bands if value < limit), above)


def queue(share):
    """How much of a road is queued, from its queue storage ratio (the queue's length over the road's)."""
    if not share or share <= 0:
        return "no queue"
    return band(share, ((0.125, "a short queue at the stop line only"), (0.375, "a queue over about a quarter of it"),
                        (0.625, "a queue over about half of it"), (LONG_SHARE, "a queue over more than half of it")),
                "a queue reaching back to its far end")


def saturation(ratio):
    """A lane's queue against what one green lets through (1: just all of it)."""
    return band(ratio, ((0.5, "well below saturation: one green clears its queue easily"),
                        (0.85, "nearing saturation: its queue needs most of one green"),
                        (1.05, "at saturation: its queue needs a whole green")),
                "over saturation: its queue can't clear in one green")


def road(name, state, behind=None):
    """A road into a signal: its queue, signal to signal where there is one behind, and its saturation. state:
    Controller.road_state's."""
    said = f"{name}{f' (from signal {behind} to this one)' if behind else ''} has {queue(state['queue_share'])}"
    return f"{said}, and is {saturation(state['saturation'])}." if state["queue_share"] else f"{said}."


def load(share):
    return band(share, ((0.01, "empty"), (0.15, "nearly empty"), (0.4, "lightly loaded"), (0.65, "about half full"),
                        (0.9, "well filled")), "full")


def where(share):
    """A place on an approach, from the distance left as a share of it."""
    return band(share, ((1 / 3, "close to the stop line"), (2 / 3, "about halfway along its approach")),
                "at the start of its approach")


def when(seconds):
    return band(seconds, ((5, "within moments"), (15, "shortly"), (40, "in under a minute")), "only after a while")


def margin(seconds):
    """How far an arrival is from a change of the signal."""
    return band(seconds, ((3, "just"), (10, "a few seconds")), "long")


def vehicles(count):
    return band(count, ((1, "no vehicles"), (2, "one vehicle"), (5, "a few vehicles"), (10, "several vehicles")),
                "many vehicles")


def against(mine, others):
    """How much more or fewer mine is than others."""
    if mine == others:
        return "about as many"
    if not others:
        return "there is nobody else"
    return band(mine / others, ((0.5, "less than half as many"), (0.8, "clearly fewer"), (1.0, "nearly as many"),
                                (1.25, "only slightly more"), (2.0, "clearly more")), "more than twice as many")


def more_on_bus(people, others, than):
    """Whether more people are on the bus, the fact the rule and the yes/no models are asked about, and by how much."""
    return f"{'More' if people > others else 'No more'} people are on the bus than {than}: {against(people, others)}."


def route(ahead, noun="bus"):
    """The road ahead (Controller.route_ahead), nearest junction first; its last two sentences are ACMS's."""
    found = {}
    for number, entry in enumerate(ahead, 1):
        found[f"ahead_{number}"] = road(
            f"{'The next road' if number == 1 else 'The road after that'} on the {noun}'s route, "
            f"{'from signal ' + entry['from_signal'] + ' ' if entry['from_signal'] else ''}to signal {entry['junction']},",
            entry)[:-1] + f"; the signal at its end is {SIGNAL_WORDS.get(entry['signal'], 'red')}."
    clear = road_words.route(ahead, noun)
    return {**found, "route_clear": clear["route_clear"], "route_free": clear["route_free"]}


def trade(how, gained, lost):
    """The estimate of what priority gains the bus's passengers and costs the others, in person-seconds."""
    if not gained and not lost:
        return f"By the plan's timings priority gains nothing: {how}."
    much = "at no cost to those queued across" if not lost else band(gained / lost, (
        (0.5, "far less time than it costs those queued across"), (0.95, "less time than it costs those queued across"),
        (1.05, "about as much time as it costs those queued across"),
        (2.0, "more time than it costs those queued across")), "far more time than it costs those queued across")
    return (f"By the plan's timings, {how} would save the bus's passengers {'time ' if not lost else ''}{much}, so it moves "
            f"{'more' if gained > lost else 'fewer' if gained < lost else 'no more'} people.")
