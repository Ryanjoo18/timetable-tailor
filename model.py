from __future__ import annotations
import collections
from collections.abc import Iterable, Mapping
import contextlib
import dataclasses
import datetime
import itertools
import math
import re
from typing import Any
import urllib.parse
from ortools.sat.python import cp_model
import requests

API_BASE_URL = "https://api.nusmods.com/v2"
VENUE_COORDINATE_URL = "https://raw.githubusercontent.com/nusmodifications/nusmods/master/website/api/optimiser/_constants/venues.json"
EARTH_RADIUS_METRES = 6_371_000
REFERENCE_LATITUDE = 1.2966
REFERENCE_LONGITUDE = 103.7764
MISSING_VENUE_PENALTY_METRES = 1500
WEEKDAYS = ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday")
FEASIBLE_STATUSES = (cp_model.OPTIMAL, cp_model.FEASIBLE)
LESSON_ABBREVIATIONS = {
    "Design Lecture": "DLEC",
    "Laboratory": "LAB",
    "Lecture": "LEC",
    "Packaged Lecture": "PLEC",
    "Packaged Tutorial": "PTUT",
    "Recitation": "REC",
    "Sectional Teaching": "SEC",
    "Seminar-Style Module Class": "SEM",
    "Tutorial": "TUT",
    "Tutorial Type 2": "TUT2",
    "Tutorial Type 3": "TUT3",
    "Workshop": "WS"
}

ClassKey = tuple[str, str, str]
EventId = tuple[ClassKey, int]
Coordinates = tuple[float, float]
ExamInterval = tuple[datetime.datetime, datetime.datetime] | None

class DataSourceError(RuntimeError):
    """Indicate a failed data request or an unexpected remote response."""

def normalise_course_codes(codes: Iterable[str] | str | None) -> list[str]:
    """Return unique, uppercase course codes in their original order.

    Args:
        codes: Course codes, a comma/semicolon/whitespace-separated string,
            or None.

    Returns:
        Normalised course codes with blank entries and duplicates removed.
    """
    # Split free-form input on commas, semicolons, or whitespace.
    if isinstance(codes, str):
        codes = re.split(r"[,;\s]+", codes)

    # Uppercase codes and remove duplicates while preserving their order.
    return list(dict.fromkeys(str(code).strip().upper() for code in (codes or [])
                              if code is not None and str(code).strip()))

def get_academic_year() -> str:
    """Return the current NUS academic year, which begins in August."""
    today = datetime.date.today()
    if today.month >= 8:
        year = today.year
    else:
        year = today.year - 1
    return f"{year}-{year + 1}"

@dataclasses.dataclass(frozen=True)
class PlannerRequest:
    """Store the user's course selections and solver settings.

    Attributes:
        completed_courses: Courses already completed by the user.
        candidate_courses: Candidates in descending preference order.
        semester: Semester in which the courses will be taken.
        exact_num_courses: Required number of selected courses.
        required_courses: Courses that must appear in every solution.
        max_solutions: Maximum number of alternative timetables to return.
        distinct_course_sets: Whether alternatives must select different courses.
        academic_year: NUS academic year in YYYY-YYYY format.
        time_limit: Maximum seconds allowed for each solver pass.
    """
    completed_courses: frozenset[str]
    candidate_courses: tuple[str, ...]
    semester: int
    exact_num_courses: int
    required_courses: frozenset[str]
    max_solutions: int
    distinct_course_sets: bool
    academic_year: str
    time_limit: float

    def __post_init__(self) -> None:
        """Reject an empty candidate list or a course count exceeding its size."""
        # A planning request needs at least one candidate course.
        if not self.candidate_courses:
            raise ValueError("Select at least one candidate course.")

        # The requested count cannot exceed the number of candidates.
        if self.exact_num_courses > len(self.candidate_courses):
            raise ValueError("The requested number of courses exceeds the number of candidates.")

class NUSModsClient:
    """Fetch NUSMods data through a reusable HTTP session.

    Attributes:
        timeout: Maximum seconds allowed for each HTTP request.
        session: HTTP session closed when the context manager exits.
    """

    def __init__(self, timeout: float = 20) -> None:
        """Create an HTTP session with the requested timeout in seconds."""
        self.timeout = timeout
        self.session = requests.Session()

    def __enter__(self) -> NUSModsClient:
        """Return this client for use within a with statement."""
        return self

    def __exit__(self, exc_type: Any, exc: Any, traceback: Any) -> None:
        """Close the HTTP session when leaving a with statement."""
        self.session.close()

    def _get_json(self, url: str, expected_type: type) -> Any:
        """Fetch JSON and check that its outer container has the expected type.

        Args:
            url: Endpoint to request.
            expected_type: Required type of the decoded JSON response.

        Returns:
            The decoded JSON payload.

        Raises:
            DataSourceError: The request, JSON decoding, or type check fails.
        """
        try:
            response = self.session.get(url, timeout=self.timeout)
            response.raise_for_status()
            payload = response.json()
        except (requests.RequestException, ValueError) as error:
            raise DataSourceError(f"Could not load NUSMods data: {error}") from error

        if not isinstance(payload, expected_type):
            raise DataSourceError("NUSMods returned an unexpected response format.")

        return payload

    def course_catalog(self, academic_year: str) -> dict[str, dict]:
        """Return course titles and semester availability for an academic year.

        Args:
            academic_year: NUS academic year in YYYY-YYYY format.

        Returns:
            Course metadata indexed by normalised course code.

        Raises:
            DataSourceError: The response is unavailable, invalid, or empty.
        """
        records = self._get_json(f"{API_BASE_URL}/{academic_year}/moduleList.json", list)
        catalog = {}
        for record in records:
            if not isinstance(record, dict) or not record.get("moduleCode"):
                continue
            code = str(record.get("moduleCode")).strip().upper()
            semesters = tuple(int(s) for s in (record.get("semesters") or []) if str(s).isdigit())
            catalog[code] = {"title": str(record.get("title") or ""), "semesters": semesters}

        if not catalog:
            raise DataSourceError("NUSMods returned an empty course catalogue.")

        return catalog

    def course(self, code: str, academic_year: str) -> dict:
        """Return one course's NUSMods record for an academic year.

        Args:
            code: Normalised course code to retrieve.
            academic_year: NUS academic year in YYYY-YYYY format.

        Returns:
            The course's API record.

        Raises:
            DataSourceError: Loading fails or the record has a different code.
        """
        payload = self._get_json(f"{API_BASE_URL}/{academic_year}/courses/{code}.json", dict)
        if str(payload.get("moduleCode", "")).strip().upper() != code:
            raise DataSourceError(f"NUSMods returned an unexpected record for {code}.")
        return payload

    def venues(self) -> dict:
        """Return venue metadata from the configured coordinate source."""
        return self._get_json(VENUE_COORDINATE_URL, dict)

def prerequisite_satisfied(tree: Any, completed_courses: Iterable[str]) -> bool:
    """Check a prerequisite tree against the user's completed courses.

    Args:
        tree: A course code, nested and/or dictionary, or None.
        completed_courses: Normalised codes of courses already completed.

    Returns:
        Whether the completed courses satisfy the prerequisite tree.
    """
    # An absent prerequisite tree imposes no prerequisite requirement.
    if tree is None:
        return True

    # A leaf is a course code, optionally followed by a grade qualifier.
    if isinstance(tree, str):
        return tree.split(":", 1)[0].strip().upper() in completed_courses

    if isinstance(tree, dict):
        if "and" in tree:
            # Every child of an AND node must be satisfied.
            children = tree.get("and")
            return all(prerequisite_satisfied(c, completed_courses) for c in children)
        if "or" in tree:
            # At least one child of an OR node must be satisfied.
            children = tree.get("or")
            return any(prerequisite_satisfied(c, completed_courses) for c in children)
    return False

def get_semester_data(course: Mapping[str, Any], semester: int) -> dict | None:
    """Return the requested semester record, or None if it is absent."""
    records = course.get("semesterData") or []
    for record in records:
        if isinstance(record, dict) and record.get("semester") == semester:
            return record
    return None

def time_to_minutes(time: str) -> int:
    """Convert an HHMM time string to minutes after midnight."""
    hours, minutes = divmod(int(time), 100)
    return hours * 60 + minutes

def teaching_weeks(raw_weeks: Any) -> frozenset[int]:
    """Return the listed teaching weeks, or weeks 1-13 if no list exists."""
    if not isinstance(raw_weeks, list):
        return frozenset(range(1, 14))
    weeks = frozenset(int(week) for week in raw_weeks)
    return weeks

@dataclasses.dataclass(frozen=True)
class Meeting:
    """Store a single lesson meeting.

    Attributes:
        day: Weekday name used by NUSMods.
        start: Start time in minutes after midnight.
        end: End time in minutes after midnight.
        venue: Normalised venue code, or an empty string if missing.
        weeks: Teaching weeks in which the meeting occurs.
    """
    day: str
    start: int
    end: int
    venue: str
    weeks: frozenset[int]

def parse_meeting(record: Mapping[str, Any]) -> Meeting:
    """Convert a NUSMods lesson record into a Meeting."""
    day = str(record.get("day") or "")
    start = time_to_minutes(record.get("startTime"))
    end = time_to_minutes(record.get("endTime"))
    return Meeting(day, start, end, str(record.get("venue") or "").strip().upper(), teaching_weeks(record.get("weeks")))

def lessons_overlap(first: Meeting, second: Meeting) -> bool:
    """Check whether two lessons overlap in weekday, week, and time."""
    # Lessons on different weekdays cannot overlap.
    if first.day != second.day:
        return False
    # The lessons must share at least one teaching week to clash.
    if not first.weeks.intersection(second.weeks):
        return False
    # Adjacent lessons are allowed: touching endpoints do not overlap.
    return first.start < second.end and second.start < first.end

def class_groups_overlap(first: Iterable[Meeting], second: Iterable[Meeting]) -> bool:
    """Check whether any meeting in one group overlaps the other group."""
    # A single overlapping pair is enough to make two groups incompatible.
    return any(lessons_overlap(a, b) for a in first for b in second)

def exam_period(record: Mapping[str, Any]) -> ExamInterval:
    """Return an exam's timezone-aware interval, or None if it has no exam.

    Args:
        record: Semester data containing examDate and examDuration.

    Returns:
        The start and end datetimes, or None when exam details are absent.
    """
    stamp = record.get("examDate")
    duration = record.get("examDuration")
    # Courses without an exam have no exam interval to compare.
    if not stamp or duration is None:
        return None
    start = datetime.datetime.fromisoformat(str(stamp).replace("Z", "+00:00"))
    if start.tzinfo is None:
        start = start.replace(tzinfo=datetime.timezone.utc)
    minutes = int(duration)
    return start, start + datetime.timedelta(minutes=minutes)

def exams_overlap(first: ExamInterval, second: ExamInterval) -> bool:
    """Check whether two exam intervals overlap, allowing absent exams."""
    return bool(first and second and first[0] < second[1] and second[0] < first[1])

@dataclasses.dataclass(frozen=True)
class Course:
    """Store a course and its available class groups.

    Attributes:
        code: Normalised course code.
        title: Course title from NUSMods.
        groups: Meetings indexed by lesson type and class number.
        exam: Exam interval, or None if the course has no exam.
    """
    code: str
    title: str
    groups: Mapping[tuple[str, str], tuple[Meeting, ...]]
    exam: ExamInterval

def parse_course(code: str, record: dict, semester_data: dict) -> Course:
    """Convert course and semester API records into a Course.

    Args:
        code: Normalised course code.
        record: Full course API record.
        semester_data: API record for the selected semester.

    Returns:
        A course containing grouped meetings and its exam interval.

    Raises:
        ValueError: A lesson record or its identifying fields are invalid.
        TypeError: A lesson or exam value cannot be converted.
    """
    groups: dict[tuple[str, str], list[Meeting]] = collections.defaultdict(list)
    timetable = semester_data.get("timetable", [])

    for lesson in timetable:
        if not isinstance(lesson, dict):
            raise ValueError("A timetable contains an invalid lesson record.")
        lesson_type = lesson.get("lessonType")
        class_no = lesson.get("classNo")
        if not lesson_type or class_no is None or not str(class_no).strip():
            raise ValueError("A lesson is missing its lesson type or class number.")
        groups[(str(lesson_type), str(class_no))].append(parse_meeting(lesson))

    return Course(code,
                  str(record.get("title") or ""),
                  {key: tuple(meetings) for key, meetings in groups.items()},
                  exam_period(semester_data))

def load_eligible_courses(request: PlannerRequest, client: NUSModsClient) -> tuple[dict[str, Course], dict[str, list[str]]]:
    """Load candidates and record the first reason each course is excluded.

    Args:
        request: Course selections and semester settings.
        client: Client used to load course records.

    Returns:
        Eligible courses indexed by code, followed by excluded courses mapped
        to their exclusion reasons.
    """
    eligible = {}
    excluded = {}
    for code in request.candidate_courses:
        # Stop at the first exclusion reason, starting with completed courses.
        if code in request.completed_courses:
            excluded[code] = ["Already completed"]
            continue

        # Retrieve the full course record before checking semester eligibility.
        try:
            record = client.course(code, request.academic_year)
        except DataSourceError:
            # Keep a failed download separate from an academic eligibility failure.
            excluded[code] = ["Could not retrieve course data from NUSMods."]
            continue

        # Find the course record for the requested semester.
        semester_data = get_semester_data(record, request.semester)
        # Reject courses that are not offered in the selected semester.
        if semester_data is None:
            excluded[code] = [f"Not offered in Semester {request.semester}"]
        # Only check prerequisites after confirming semester availability.
        elif not prerequisite_satisfied(record.get("prereqTree"), request.completed_courses):
            excluded[code] = ["Prerequisites not satisfied"]
        else:
            try:
                eligible[code] = parse_course(code, record, semester_data)
            except (ValueError, TypeError) as error:
                excluded[code] = [f"Invalid course data: {error}"]

    return eligible, excluded

def latlon_to_xy(latitude: float, longitude: float) -> Coordinates:
    """Project latitude and longitude to local Cartesian coordinates in metres."""
    x = EARTH_RADIUS_METRES * math.cos(math.radians(REFERENCE_LATITUDE)) * math.radians(longitude - REFERENCE_LONGITUDE)
    y = EARTH_RADIUS_METRES * math.radians(latitude - REFERENCE_LATITUDE)
    return x, y

def parse_venue_coordinates(records: Mapping[str, Any]) -> dict[str, Coordinates]:
    """Map usable NUS venue codes to Cartesian coordinates in metres."""
    locations = {}
    for code, metadata in records.items():
        raw = metadata.get("location") if isinstance(metadata, dict) else None
        if not isinstance(raw, dict):
            continue
        try:
            longitude, latitude = float(raw.get("x")), float(raw.get("y"))
        except (TypeError, ValueError):
            continue
        if 1 <= latitude <= 2 and 103 <= longitude <= 105:
            locations[str(code).strip().upper()] = latlon_to_xy(latitude, longitude)
    return locations

def is_online_venue(venue: str) -> bool:
    """Check whether a venue code identifies an online lesson."""
    return venue.startswith(("E-LEARN", "E-HYBRID", "ONLINE", "ZOOM", "VIRTUAL"))

def venue_distance_metres(first: str, second: str, coordinates: Mapping[str, Coordinates]) -> int:
    """Return rounded straight-line distance, or the missing-venue penalty.

    Args:
        first: Origin venue code.
        second: Destination venue code.
        coordinates: Cartesian venue coordinates in metres.

    Returns:
        Integer distance or the configured penalty if either venue is missing.
    """
    xy1, xy2 = coordinates.get(first), coordinates.get(second)
    if xy1 is None or xy2 is None:
        return MISSING_VENUE_PENALTY_METRES
    return round(math.hypot(xy2[0] - xy1[0], xy2[1] - xy1[1]))

def load_venue_coordinates(client: NUSModsClient) -> tuple[dict[str, Coordinates], list[str]]:
    """Return parsed venue coordinates and any data-availability warnings."""
    try:
        locations = parse_venue_coordinates(client.venues())
    except DataSourceError:
        return {}, ["NUSMods venue coordinates could not be loaded; travel uses the missing-venue penalty."]
    if not locations:
        return {}, ["NUSMods returned no usable venue coordinates; travel uses the missing-venue penalty."]

    return locations, []

@dataclasses.dataclass(frozen=True)
class PreparedProblem:
    """Store course data and conflicts shared by all alternative solves.

    Attributes:
        courses: Eligible courses indexed by code.
        groups: Meetings indexed by course, lesson type, and class number.
        coordinates: Cartesian venue coordinates in metres.
        blocked_groups: Groups containing overlapping meetings of their own.
        class_conflicts: Pairs of groups that cannot both be selected.
        exam_conflicts: Pairs of courses with overlapping exams.
        patterns: Weekly meeting patterns mapped to occurrence counts.
        events: Physical meetings indexed by group key and meeting index.
    """
    courses: Mapping[str, Course]
    groups: Mapping[ClassKey, tuple[Meeting, ...]]
    coordinates: Mapping[str, Coordinates]
    blocked_groups: tuple[ClassKey, ...]
    class_conflicts: tuple[tuple[ClassKey, ClassKey], ...]
    exam_conflicts: tuple[tuple[str, str], ...]
    patterns: Mapping[tuple[str, tuple[EventId, ...]], int]
    events: Mapping[EventId, Meeting]

def travel_meeting_patterns(groups: Mapping[ClassKey, tuple[Meeting, ...]]) -> tuple[dict, dict]:
    """Count identical weekday meeting sets across teaching weeks.

    Args:
        groups: Class-group keys mapped to their meetings.

    Returns:
        Pattern occurrence counts and physical meetings indexed by event ID.
        Each event ID identifies a particular meeting within a class group.
    """
    meetings_by_week: dict[tuple[int, str], set[EventId]] = collections.defaultdict(set)
    events = {}
    # Give each physical meeting its own ID, even at a shared venue.
    for key, meetings in groups.items():
        for meeting_index, meeting in enumerate(meetings):
            if is_online_venue(meeting.venue):
                continue
            event_id = (key, meeting_index)
            events[event_id] = meeting
            for week in meeting.weeks:
                meetings_by_week[(week, meeting.day)].add(event_id)
    patterns: dict[tuple[str, tuple[EventId, ...]], int] = collections.defaultdict(int)
    # Weeks with identical weekday meetings share one weighted travel route.
    for (_, day), event_ids in sorted(meetings_by_week.items()):
        patterns[(day, tuple(sorted(event_ids)))] += 1
    return dict(patterns), events

def prepare_problem(courses: Mapping[str, Course], coordinates: Mapping[str, Coordinates]) -> PreparedProblem:
    """Precompute lesson clashes, exam clashes, and weekly travel patterns.

    Args:
        courses: Eligible courses indexed by code.
        coordinates: Cartesian venue coordinates in metres.

    Returns:
        Static problem data that can be reused when rebuilding the model.
    """
    groups = {(code, lesson_type, class_no): meetings
              for code, course in sorted(courses.items())
              for (lesson_type, class_no), meetings in sorted(course.groups.items())}
    # A group with overlapping meetings is invalid even on its own.
    blocked = tuple(key for key, meetings in groups.items()
                    if any(lessons_overlap(a, b) for a, b in itertools.combinations(meetings, 2)))
    conflicts = []
    for first, second in itertools.combinations(groups, 2):
        # The selection constraint already excludes these alternative groups.
        if first[:2] == second[:2]:
            continue
        if class_groups_overlap(groups[first], groups[second]):
            conflicts.append((first, second))
    exam_conflicts = tuple((a, b) for a, b in itertools.combinations(sorted(courses), 2)
                           if exams_overlap(courses[a].exam, courses[b].exam))
    patterns, events = travel_meeting_patterns(groups)
    return PreparedProblem(dict(courses), groups, dict(coordinates), blocked,
                           tuple(conflicts), exam_conflicts, patterns, events)

@dataclasses.dataclass
class ModelVariables:
    """Store a CP-SAT model, its decisions, and its objective expressions.

    Attributes:
        model: CP-SAT model containing timetable constraints.
        take: Boolean course-selection variables indexed by course code.
        choose_class: Boolean class-selection variables indexed by group key.
        preference: Total course preference expression.
        travel: Total travel distance expression across teaching weeks.
    """
    model: cp_model.CpModel
    take: dict[str, cp_model.IntVar]
    choose_class: dict[ClassKey, cp_model.IntVar]
    preference: Any
    travel: Any

    def assignment_variables(self, distinct_course_sets: bool) -> list:
        """Return decisions in a stable order for excluding prior solutions.

        Args:
            distinct_course_sets: If True, include only course-selection decisions.
                Otherwise, include class-selection decisions as well.

        Returns:
            Decision variables ordered consistently across rebuilt models.
        """
        variables = [self.take[code] for code in sorted(self.take)]
        if not distinct_course_sets:
            variables.extend(self.choose_class[key] for key in sorted(self.choose_class))
        return variables

def add_selection_constraints(model: cp_model.CpModel, take: dict, classes: dict,
                              exact_num_courses: int | None, required_courses: Iterable[str]) -> None:
    """Require the course count, must-include courses, and one group per type.

    Args:
        model: CP-SAT model to update.
        take: Course-selection variables indexed by course code.
        classes: Class-selection variables indexed by group key.
        exact_num_courses: Required course count, or None to leave it unfixed.
        required_courses: Eligible courses that must be selected.
    """
    if exact_num_courses is not None:
        model.add(sum(take.values()) == exact_num_courses)
    for code in required_courses:
        model.add(take[code] == 1)
    by_lesson_type: dict[tuple[str, str], list] = collections.defaultdict(list)
    for (code, lesson_type, _), variable in classes.items():
        by_lesson_type[(code, lesson_type)].append(variable)
    for (code, _), variables in by_lesson_type.items():
        # Select one group per lesson type only when its course is selected.
        model.add(sum(variables) == take[code])

def add_clash_constraints(model: cp_model.CpModel, problem: PreparedProblem,
                          take: dict, classes: dict) -> None:
    """Prevent internal lesson clashes, class-group clashes, and exam clashes."""
    # Disable invalid groups before excluding conflicts between choices.
    for key in problem.blocked_groups:
        model.add(classes[key] == 0)
    for first, second in problem.class_conflicts:
        model.add(classes[first] + classes[second] <= 1)
    for first, second in problem.exam_conflicts:
        model.add(take[first] + take[second] <= 1)

def add_travel_objective(model: cp_model.CpModel, problem: PreparedProblem, classes: dict) -> Any:
    """Build chronological routes and return their total travel expression.

    Args:
        model: CP-SAT model to receive the route constraints.
        problem: Meetings, coordinates, and repeated weekly patterns.
        classes: Class-selection variables indexed by group key.

    Returns:
        Total travel distance across all occurrences of each weekly pattern.
    """
    travel_terms = []
    for pattern_index, ((_, event_ids), repetitions) in enumerate(problem.patterns.items()):
        ordered = sorted(event_ids, key=lambda key: (problem.events[key].start, problem.events[key].end, key))
        if len(ordered) < 2:
            continue
        arcs, selected = [], []
        for i, event_id in enumerate(ordered, start=1):
            meeting = problem.events[event_id]
            chosen = classes[event_id[0]]
            selected.append(chosen)
            # Unselected meetings use self-loops; selected meetings join the route.
            arcs.append((i, i, chosen.negated()))
            # Dummy node 0 starts and ends the route without travel cost.
            arcs.append((0, i, model.new_bool_var(f"p{pattern_index}_first_{i}")))
            arcs.append((i, 0, model.new_bool_var(f"p{pattern_index}_last_{i}")))
            for j in range(i + 1, len(ordered) + 1):
                following = problem.events[ordered[j - 1]]
                if meeting.end > following.start:
                    continue
                transition = model.new_bool_var(f"p{pattern_index}_edge_{i}_{j}")
                arcs.append((i, j, transition))
                metres = venue_distance_metres(meeting.venue, following.venue, problem.coordinates)
                # Weight this transition by the number of matching weeks.
                if metres:
                    travel_terms.append(repetitions * metres * transition)
        # An empty pattern selects only the dummy node self-loop.
        empty_day = model.new_bool_var(f"p{pattern_index}_empty")
        arcs.append((0, 0, empty_day))
        model.add(sum(selected) == 0).only_enforce_if(empty_day)
        model.add(sum(selected) >= 1).only_enforce_if(empty_day.negated())
        model.add_circuit(arcs)
    return sum(travel_terms)

def build_model(problem: PreparedProblem,
                exact_num_courses: int | None,
                preference_scores: Mapping[str, int],
                required_courses: Iterable[str] = ()) -> ModelVariables:
    """Build a fresh timetable model from prepared problem data.

    Args:
        problem: Eligible courses, conflicts, coordinates, and travel patterns.
        exact_num_courses: Required course count, or None for diagnostic solves.
        preference_scores: Course codes mapped to integer preference scores.
        required_courses: Eligible courses that must be selected.

    Returns:
        The model, decision variables, and both objective expressions.
    """
    model = cp_model.CpModel()
    take = {code: model.new_bool_var(f"take_{code}") for code in sorted(problem.courses)}
    classes = {key: model.new_bool_var("_".join(key)) for key in sorted(problem.groups)}
    add_selection_constraints(model, take, classes, exact_num_courses, required_courses)
    add_clash_constraints(model, problem, take, classes)
    preference = sum(preference_scores[code] * variable for code, variable in take.items())
    travel = add_travel_objective(model, problem, classes)
    return ModelVariables(model, take, classes, preference, travel)

def solve_model(model: cp_model.CpModel, time_limit: float = 20) -> tuple[Any, Any]:
    """Solve a CP-SAT model within the requested time limit.

    Args:
        model: Model containing the active objective and constraints.
        time_limit: Maximum solver runtime in seconds.

    Returns:
        The solver and its resulting status.

    Raises:
        RuntimeError: OR-Tools reports an invalid model.
    """
    solver = cp_model.CpSolver()
    solver.parameters.max_time_in_seconds = time_limit
    solver.parameters.num_search_workers = 8
    status = solver.solve(model)
    if status == cp_model.MODEL_INVALID:
        raise RuntimeError("The timetable model failed OR-Tools validation.")
    return solver, status

def expression_value(solver: Any, expression: Any) -> int:
    """Return an integer constant or evaluate a solved integer expression."""
    return expression if isinstance(expression, int) else solver.value(expression)

@dataclasses.dataclass
class SolveOutcome:
    """Store both optimisation statuses and the retained feasible assignment.

    Attributes:
        solver: Solver holding the retained assignment, or None if none exists.
        preference_status: Status of the preference maximisation pass.
        travel_status: Status of the travel minimisation pass, if attempted.
        best_preference: Preference score fixed before the travel pass.
        warnings: Messages describing incomplete optimisation passes.
    """
    solver: Any | None
    preference_status: Any
    travel_status: Any = cp_model.UNKNOWN
    best_preference: int | None = None
    warnings: list[str] = dataclasses.field(default_factory=list)

    @property
    def proven_optimal(self) -> bool:
        """Return whether both optimisation passes proved optimality."""
        return self.preference_status == cp_model.OPTIMAL and self.travel_status == cp_model.OPTIMAL

def optimise_preferences_then_travel(variables: ModelVariables, time_limit: float) -> SolveOutcome:
    """Maximise preferences, then minimise travel at the resulting score.

    Args:
        variables: Model, decisions, and both objective expressions.
        time_limit: Maximum runtime in seconds for each solver pass.

    Returns:
        Both statuses, warnings, and the best retained feasible assignment.
        If preference optimality is unproved, travel is minimised at the best
        preference score found rather than a proven global optimum.

    Raises:
        RuntimeError: The travel pass rejects the previously feasible model.
    """
    # First maximise preferences without trading them for shorter travel.
    variables.model.maximize(variables.preference)
    pref_solver, pref_status = solve_model(variables.model, time_limit)
    if pref_status not in FEASIBLE_STATUSES:
        return SolveOutcome(None, pref_status)
    best_preference = expression_value(pref_solver, variables.preference)
    # Fix the score found above before switching to the travel objective.
    variables.model.add(variables.preference == best_preference)
    variables.model.minimize(variables.travel)
    walk_solver, walk_status = solve_model(variables.model, time_limit)
    warnings = []
    if pref_status != cp_model.OPTIMAL:
        warnings.append("A preference solve returned a feasible score without proving it optimal.")
    if walk_status in FEASIBLE_STATUSES:
        return SolveOutcome(walk_solver, pref_status, walk_status, best_preference, warnings)
    if walk_status == cp_model.INFEASIBLE:
        raise RuntimeError("The travel pass rejected a timetable already found feasible.")
    # Retain the feasible first-pass assignment if the travel pass times out.
    warnings.append("Travel optimisation reached its limit; a feasible timetable from the preference pass was retained.")
    return SolveOutcome(pref_solver, pref_status, walk_status, best_preference, warnings)

def extract_solution(variables: ModelVariables, outcome: SolveOutcome) -> dict:
    """Convert a feasible solver assignment into course and class selections."""
    solver = outcome.solver
    return {
        "selected": [code for code, variable in variables.take.items() if solver.value(variable)],
        "classes": {key[:2]: key[2] for key, variable in variables.choose_class.items() if solver.value(variable)},
        "preference_score": outcome.best_preference,
        "travel_penalty": expression_value(solver, variables.travel),
        "proven_optimal": outcome.proven_optimal,
    }

def generate_solutions(problem: PreparedProblem, request: PlannerRequest,
                       preference_scores: Mapping[str, int]) -> tuple[list[dict], str, list[str]]:
    """Generate alternatives by excluding each previous Boolean assignment.

    Args:
        problem: Prepared course data and constraints.
        request: Course-count, alternative, and runtime settings.
        preference_scores: Integer preference scores indexed by course code.

    Returns:
        Readable solutions, the final preference search status, and warnings.
    """
    solutions, forbidden_assignments, warnings = [], [], []
    search_status = "UNKNOWN"
    for _ in range(request.max_solutions):
        # Rebuild so earlier objective equalities do not restrict alternatives.
        variables = build_model(problem, request.exact_num_courses, preference_scores, request.required_courses)
        assignment = variables.assignment_variables(request.distinct_course_sets)
        # Exclude complete prior assignments in the same stable variable order.
        if forbidden_assignments:
            variables.model.add_forbidden_assignments(assignment, forbidden_assignments)
        outcome = optimise_preferences_then_travel(variables, request.time_limit)
        warnings.extend(outcome.warnings)
        search_status = cp_model.CpSolver().status_name(outcome.preference_status)
        if outcome.solver is None:
            if outcome.preference_status == cp_model.UNKNOWN:
                warnings.append("The search stopped before another feasible timetable could be found.")
            break
        # Store Boolean exclusions separately from the readable result.
        forbidden_assignments.append(tuple(outcome.solver.value(variable) for variable in assignment))
        solutions.append(extract_solution(variables, outcome))
    return solutions, search_status, list(dict.fromkeys(warnings))

def generate_nusmods_link(solution: dict, semester: int) -> str:
    """Return a NUSMods share URL for the selected courses and classes.

    Args:
        solution: Selected course codes and class allocations from the solver.
        semester: Semester to encode in the timetable URL.

    Returns:
        A share URL whose query maps each course to its lesson abbreviations
        and class numbers, such as MA2202S=LEC:1,TUT:1.
    """
    params = []
    for code in solution["selected"]:
        classes = []
        for (course, lesson_type), class_no in solution["classes"].items():
            if course == code and lesson_type in LESSON_ABBREVIATIONS:
                abbreviation = LESSON_ABBREVIATIONS[lesson_type]
                classes.append((abbreviation, class_no))

        class_parts = []
        for lesson_type, class_no in sorted(classes):
            class_parts.append(f"{lesson_type}:{class_no}")

        params.append((code, ",".join(class_parts)))

    return f"https://nusmods.com/timetable/sem-{semester}/share?{urllib.parse.urlencode(params, safe=':,()')}"

def format_solution(solution: dict,
                    problem: PreparedProblem,
                    request: PlannerRequest,
                    preference_scores: Mapping[str, int]) -> dict:
    """Adapt a solver solution to the app's existing result format.

    Args:
        solution: Raw selected courses, classes, scores, and optimality flag.
        problem: Prepared course titles and meeting details.
        request: Request supplying the semester for the NUSMods link.
        preference_scores: Scores used to order the displayed courses.

    Returns:
        Display-ready courses, meeting rows, share URL, and solver metadata.
    """
    courses = sorted(solution["selected"], key=lambda code: -preference_scores[code])
    rows = []
    for (code, lesson_type), class_no in solution["classes"].items():
        for meeting in problem.groups[(code, lesson_type, class_no)]:
            start_hours, start_minutes = divmod(meeting.start, 60)
            end_hours, end_minutes = divmod(meeting.end, 60)
            rows.append({
                "course": code, "course_title": problem.courses[code].title,
                "lesson_type": lesson_type, "class_no": class_no,
                "day": meeting.day, "start": f"{start_hours:02}{start_minutes:02}",
                "end": f"{end_hours:02}{end_minutes:02}", "venue": meeting.venue,
                "weeks": sorted(meeting.weeks),
            })
    rows.sort(key=lambda row: (WEEKDAYS.index(row["day"]), row["start"], row["course"], row["lesson_type"]))
    return {
        "courses": courses,
        "course_titles": {code: problem.courses[code].title for code in courses},
        "meetings": rows,
        "nusmods_url": generate_nusmods_link(solution, request.semester),
        "proven_optimal": solution["proven_optimal"],
        "preference_score": solution["preference_score"],
        "travel_penalty": solution["travel_penalty"],
    }

def diagnose_infeasibility(problem: PreparedProblem,
                           request: PlannerRequest,
                           scores: Mapping[str, int],
                           excluded: dict, search_status: str) -> str:
    """Explain missing solutions using bounded, independent diagnostic solves.

    Args:
        problem: Prepared courses and constraints from the planning request.
        request: Requested course count, required courses, and runtime limit.
        scores: Course preference scores used when rebuilding models.
        excluded: Excluded course codes mapped to reasons.
        search_status: Final status of the main preference search.

    Returns:
        Diagnostic text describing eligibility, compatible subsets, and any
        proven incompatible course pairs. A timeout does not prove infeasibility.
    """
    unavailable = sorted(request.required_courses - problem.courses.keys())
    if unavailable:
        return "Must-include courses are not eligible:\n" + "\n".join(
            f"{code}: {'; '.join(excluded.get(code, ['Unavailable']))}" for code in unavailable)
    if len(problem.courses) < request.exact_num_courses:
        lines = [f"Only {len(problem.courses)} candidates are eligible; {request.exact_num_courses} courses were requested."]
    elif search_status == "INFEASIBLE":
        lines = ["The solver proved that no timetable satisfies the requested course count and constraints."]
    else:
        lines = ["The search stopped without finding a timetable. This does not prove the request is infeasible."]
    if not problem.courses:
        return "\n".join(lines + ["Check the excluded candidate courses."])

    # Relax only the course count to find a compatible subset.
    variables = build_model(problem, None, scores, request.required_courses)
    variables.model.maximize(sum(variables.take.values()))
    solver, status = solve_model(variables.model, min(request.time_limit, 30))
    if status in FEASIBLE_STATUSES:
        selected = [code for code, variable in variables.take.items() if solver.value(variable)]
        label = "Proven maximum" if status == cp_model.OPTIMAL else "Best found, not proven maximum"
        lines.extend([f"{label} number of compatible courses: {len(selected)}.",
                      "One compatible subset: " + (", ".join(selected) or "(none)")])
    elif status == cp_model.INFEASIBLE:
        lines.append("The must-include courses cannot be scheduled together.")
    else:
        lines.append("The diagnostic search also reached its limit without a solution.")

    # Bound diagnostic work by testing at most ten candidates in pairs.
    sample = list(problem.courses)[:10]
    pairs = []
    for first, second in itertools.combinations(sample, 2):
        subset = prepare_problem({code: problem.courses[code] for code in (first, second)}, problem.coordinates)
        variables = build_model(subset, 2, scores)
        _, pair_status = solve_model(variables.model, min(request.time_limit, 1))
        if pair_status == cp_model.INFEASIBLE:
            reason = "exam clash" if exams_overlap(problem.courses[first].exam, problem.courses[second].exam) else "lesson clash"
            pairs.append(f"{first} + {second}: {reason}")
    if pairs:
        lines.append("Proven incompatible pairs:")
        lines.extend(pairs[:15])
    lines.append(f"Pair checks cover {len(sample)} eligible candidates independently of the full must-include list; larger-group conflicts may remain.")
    return "\n".join(lines)

def optimise_timetable(completed_courses: Iterable[str],
                       candidate_courses: Iterable[str],
                       semester: int,
                       exact_num_courses: int,
                       max_solutions: int,
                       distinct_course_sets: bool,
                       academic_year: str,
                       time_limit: float,
                       required_courses: Iterable[str],
                       *,
                       client: NUSModsClient | None = None) -> dict:
    """Load course data, solve the timetable problem, and format the results.

    Args:
        completed_courses: Course codes already completed by the user.
        candidate_courses: Candidate codes in descending preference order.
        semester: Semester for which the timetable is being planned.
        exact_num_courses: Required number of selected courses.
        max_solutions: Maximum number of alternative timetables to return.
        distinct_course_sets: Whether alternatives must select different courses.
        academic_year: NUS academic year in YYYY-YYYY format.
        time_limit: Maximum seconds allowed for each solver pass.
        required_courses: Course codes that must appear in every solution.
        client: Optional data client; a new HTTP client is created if omitted.

    Returns:
        Planning results containing solutions, exclusions, warnings, and diagnostics.

    Raises:
        ValueError: Candidates are empty or the requested count exceeds them.
        RuntimeError: The solver model is invalid or its passes are inconsistent.
    """
    candidates = tuple(normalise_course_codes(candidate_courses))
    request = PlannerRequest(
        frozenset(normalise_course_codes(completed_courses)), candidates,
        semester,
        exact_num_courses,
        frozenset(normalise_course_codes(required_courses)), max_solutions,
        distinct_course_sets,
        academic_year,
        time_limit
    )
    # Earlier candidates receive higher integer preference scores.
    scores = {code: len(candidates) - rank for rank, code in enumerate(candidates)}

    with (contextlib.nullcontext(client) if client is not None else NUSModsClient()) as api:
        courses, excluded = load_eligible_courses(request, api)
        coordinates, warnings = load_venue_coordinates(api) if courses else ({}, [])

    problem = prepare_problem(courses, coordinates)

    unknown = sorted({meeting.venue for meetings in problem.groups.values() for meeting in meetings
                      if not is_online_venue(meeting.venue) and meeting.venue not in coordinates})
    if unknown:
        warnings.append("Missing GPS coordinates: " + ", ".join(venue or "(blank)" for venue in unknown) + ".")
    unsupported_types = sorted({key[1] for key in problem.groups if key[1] not in LESSON_ABBREVIATIONS})
    if unsupported_types:
        warnings.append("NUSMods share links cannot encode these lesson types: " + ", ".join(unsupported_types))

    solutions = []
    search_status = "INFEASIBLE"
    if request.required_courses.issubset(courses) and len(courses) >= request.exact_num_courses:
        solutions, search_status, solver_warnings = generate_solutions(problem, request, scores)
        warnings.extend(solver_warnings)

    return {
        "academic_year": request.academic_year,
        "semester": request.semester,
        "requested": request.exact_num_courses,
        "candidates": list(candidates),
        "eligible": list(courses),
        "excluded": excluded,
        "warnings": list(dict.fromkeys(warnings)),
        "status": "FEASIBLE" if solutions else search_status,
        "diagnostics": "" if solutions else diagnose_infeasibility(problem, request, scores, excluded, search_status),
        "solutions": [format_solution(solution, problem, request, scores) for solution in solutions],
    }
