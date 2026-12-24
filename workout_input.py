"""The workout JSON that MCP agents write themselves (*_workout_from_json tools).

Same document workout_ai.models.Workout describes, so everything downstream
(prefs.apply, garmin_convert) and a preview's output fit both. The models are
separate because the two writers need opposite things. The LLM schema is shaped
by constrained decoding: split run/timed-run classes, field order, no strictness.
An agent writes free-hand JSON and corrects it from the error text, so here:
- unknown keys are errors ("pase" must not silently become an unpaced run);
- `type` picks exactly one step model, so an error names one field, not every
  variant of a plain union;
- distance and duration together is an error instead of one being dropped.

Field descriptions are the documentation agents get: MCP sends this schema with
the tool list.
"""

from typing import Annotated, Any, List, Literal, Optional, Union

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from workout_ai.models import (
    MAX_DISTANCE_M,
    MAX_DURATION_S,
    MAX_REPEAT,
    MAX_REST_S,
    PACE,
    _check_pace_range,
    _pad_pace,
)

MAX_STEPS = 100  # per list; bounds the payload, far above any real workout

Distance = Annotated[Optional[int], Field(ge=1, le=MAX_DISTANCE_M, description="Whole metres, e.g. 1 mile = 1609")]
Duration = Annotated[Optional[int], Field(ge=1, le=MAX_DURATION_S, description="Whole seconds")]
Pace = Annotated[
    Optional[str],
    Field(
        pattern=PACE,
        description="Target pace as 'm:ss' per KILOMETRE, e.g. '3:50'. Convert min/mile first. "
        "On its own it becomes a target of ±5 s/km",
    ),
]
PaceSlow = Annotated[
    Optional[str],
    Field(pattern=PACE, description="Slow end of a pace range; 'pace' is then the fast end. Omit for a single pace"),
]


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Run(_Strict):
    """Running, by distance OR duration (exactly one). Omit pace if there is no target."""

    type: Literal["run"]
    distance: Distance = None
    duration: Duration = None
    pace: Pace = None
    pace_slow: PaceSlow = None

    _pad = field_validator("pace", "pace_slow")(_pad_pace)
    _range = model_validator(mode="after")(_check_pace_range)

    @model_validator(mode="after")
    def _extent(self):
        return _exactly_one_extent(self)


class Recovery(_Strict):
    """Easy jog with no pace target, by distance OR duration (exactly one)."""

    type: Literal["recovery"]
    distance: Distance = None
    duration: Duration = None

    @model_validator(mode="after")
    def _extent(self):
        return _exactly_one_extent(self)


class Rest(_Strict):
    """Standing or walking rest for a fixed time."""

    type: Literal["rest"]
    rest: int = Field(ge=1, le=MAX_REST_S, description="Whole seconds")


class Break(_Strict):
    """Anything without a distance or time: an exercise done in place, or rest as
    needed. The watch shows the name and waits for the lap button."""

    type: Literal["break"]
    name: str = Field(min_length=1, max_length=100, description="Shown on the watch, e.g. '30 squats'")


def _exactly_one_extent(step):
    if (step.distance is None) == (step.duration is None):
        raise ValueError(f"a {step.type} step needs exactly one of distance (metres) or duration (seconds)")
    return step


def _any_of(schema: dict[str, Any]) -> None:
    """Advertise the tagged union as `anyOf`: some model APIs reject `oneOf`/`discriminator`."""
    schema.pop("discriminator", None)
    if "oneOf" in schema:
        schema["anyOf"] = schema.pop("oneOf")


Leaf = Annotated[Union[Run, Recovery, Rest, Break], Field(discriminator="type", json_schema_extra=_any_of)]


class Repeat(_Strict):
    """Repeats its steps in order. Rest between reps goes inside, as the last step.
    Repeats can't be nested: write an outer repeat out as several groups."""

    type: Literal["repeat"]
    repeat: int = Field(ge=1, le=MAX_REPEAT, description="Number of repetitions")
    steps: List[Leaf] = Field(min_length=1, max_length=MAX_STEPS)


Step = Annotated[Union[Run, Recovery, Rest, Break, Repeat], Field(discriminator="type", json_schema_extra=_any_of)]


class Section(_Strict):
    """Warm-up or cool-down. `{}` means "until the lap button is pressed"."""

    distance: Distance = None
    duration: Duration = None
    pace: Pace = None
    pace_slow: PaceSlow = None

    _pad = field_validator("pace", "pace_slow")(_pad_pace)
    _range = model_validator(mode="after")(_check_pace_range)

    @model_validator(mode="after")
    def _extent(self):
        if self.distance is not None and self.duration is not None:
            raise ValueError("give distance or duration, not both")
        return self


EXAMPLES = [
    {
        "name": "6x400 @ 3:50",
        "warmup": {"duration": 600},
        "intervals": [
            {
                "type": "repeat",
                "repeat": 6,
                "steps": [{"type": "run", "distance": 400, "pace": "3:50"}, {"type": "rest", "rest": 90}],
            }
        ],
        "cooldown": {},
    },
    {
        "name": "15 min tempo + 2 km easy",
        "intervals": [
            {"type": "run", "duration": 900, "pace": "4:25", "pace_slow": "4:30"},
            {"type": "recovery", "distance": 2000},
        ],
    },
]


class WorkoutInput(_Strict):
    """A running workout."""

    model_config = ConfigDict(extra="forbid", json_schema_extra={"examples": EXAMPLES})

    name: str = Field(min_length=1, max_length=100, description="Workout title in Garmin, e.g. '6x400 @ 3:50'")
    warmup: Optional[Section] = Field(None, description="Easy running before the main set; omit if there is none")
    intervals: List[Step] = Field(
        min_length=1, max_length=MAX_STEPS, description="The main set in order, without warm-up and cool-down"
    )
    cooldown: Optional[Section] = Field(None, description="Easy running after the main set; omit if there is none")

    def to_workout(self) -> dict:
        """The dict parse_plan() would have returned for this workout."""
        return self.model_dump(exclude_none=True)
