from __future__ import annotations
import hashlib
import streamlit as st
import streamlit_sortables
import model
from streamlit_local_storage import LocalStorage

SORTABLE_STYLE = """
.sortable-component {
    background: transparent;
    padding: 2px 0 12px;
}
.sortable-container {
    counter-reset: course-rank;
}
.sortable-item,
.sortable-item:hover {
    box-sizing: border-box;
    width: 100%;
    min-height: 52px;
    margin: 7px 0;
    padding: 14px 16px;
    background: #f8fafc;
    color: #172b4d;
    border: 1px solid #dce4ee;
    border-radius: 10px;
    font-size: 14px;
    line-height: 1.35;
    text-align: left;
    cursor: grab;
}
.sortable-item::before {
    counter-increment: course-rank;
    content: counter(course-rank) '.  ';
    font-weight: 700;
}
.sortable-item:active { cursor: grabbing; }
"""

@st.cache_data(ttl=24 * 60 * 60, show_spinner=False)
def cached_course_catalog(academic_year: str) -> dict:
    """Return the course catalogue, cached for 24 hours.

    Args:
        academic_year: NUS academic year in YYYY-YYYY format.

    Returns:
        Course metadata indexed by course code.

    Raises:
        model.DataSourceError: NUSMods data cannot be loaded or is invalid.
    """
    # Create an API client for this uncached request.
    # The with statement closes its HTTP session even if loading fails.
    with model.NUSModsClient() as client:
        return client.course_catalog(academic_year)

@st.cache_data(ttl=24 * 60 * 60, show_spinner=False)
def cached_course_data(code: str, academic_year: str) -> dict:
    """Return one course's data, cached for 24 hours.

    Args:
        code: NUSMods course code.
        academic_year: NUS academic year in YYYY-YYYY format.

    Returns:
        The course's NUSMods API record.
    """
    with model.NUSModsClient() as client:
        return client.course(code, academic_year)

@st.cache_data(ttl=24 * 60 * 60, show_spinner=False)
def cached_venue_data() -> dict:
    """Return venue metadata, cached for 24 hours."""
    with model.NUSModsClient() as client:
        return client.venues()

class CachedNUSModsClient:
    """Provide the model's data-loading interface through Streamlit caches."""

    def course(self, code: str, academic_year: str) -> dict:
        """Return cached course data for the requested academic year."""
        return cached_course_data(code, academic_year)

    def venues(self) -> dict:
        """Return cached venue metadata."""
        return cached_venue_data()

def configure_page() -> None:
    """Set the page title, icon, and centred layout."""
    st.set_page_config(
        page_title="Timetable Tailor",
        page_icon="📅",
        layout="centered"
    )
    st.title("Timetable Tailor")

def render_academic_settings() -> tuple[str, int]:
    """Render academic settings and return the academic year and semester."""
    year = model.get_academic_year()
    left, right = st.columns(2)
    # Display the automatically selected academic year.
    with left:
        st.text_input(
            label="Academic year",
            value=year,
            disabled=True
        )
    # Let the user choose the semester to plan for.
    with right:
        semester = st.selectbox(
            label="Semester",
            options=[1, 2],
            index=1,
            key="semester"
        )
    return year, semester

def course_label(code: str, catalog: dict) -> str:
    """Return a display label containing the course code and title."""
    title = catalog.get(code, {}).get("title", "")
    return f"{code} {title}".strip()

def sync_picker(key: str, allowed: set[str]) -> None:
    """Remove saved selections that are no longer available in a picker.

    Args:
        key: Session-state key used by the course picker.
        allowed: Course codes that the picker currently accepts.
    """
    # Remove stale selections before Streamlit creates the picker widget.
    previous = st.session_state.get(key)
    st.session_state[key] = [code for code in model.normalise_course_codes(previous) if code in allowed]

def initialise_completed_courses(storage: LocalStorage) -> None:
    """Restore completed courses from browser local storage."""
    if "completed_course_picker" not in st.session_state:
        saved = storage.getItem("completed_courses")
        st.session_state["completed_course_picker"] = model.normalise_course_codes(saved)

def save_completed_courses(storage: LocalStorage) -> None:
    """Save completed courses to browser local storage."""
    completed = st.session_state["completed_course_picker"]
    storage.setItem("completed_courses", completed)

def render_course_pickers(catalog: dict, year: str, semester: int, storage: LocalStorage) -> tuple[list, list, list]:
    """Render completed, candidate, and must-include course pickers.

    Args:
        catalog: Course metadata indexed by course code.
        year: Academic year displayed beside the available course count.
        semester: Semester used to filter the candidate options.

    Returns:
        The selected completed, candidate, and must-include course lists.
    """
    available = sorted(code for code, info in catalog.items() if semester in info.get("semesters", ()))
    # Retain completed courses that are absent from the current catalogue.
    completed_options = sorted(set(catalog) | set(model.normalise_course_codes(st.session_state.get("completed_course_picker", []))))

    left, right = st.columns(2)
    with left:
        st.markdown("#### Completed courses")
        sync_picker("completed_course_picker", set(completed_options))
        completed = st.multiselect(
            label="Completed courses",
            options=completed_options,
            format_func=lambda code: course_label(code, catalog),
            placeholder="Search course code or title...",
            key="completed_course_picker",
            label_visibility="collapsed",
            wrap=True,
            on_change=save_completed_courses,
            args=(storage,)
        )

    with right:
        st.markdown("#### Candidate courses")
        completed_set = set(model.normalise_course_codes(completed))
        candidate_options = [code for code in available if code not in completed_set]
        sync_picker("candidate_course_picker", set(candidate_options))
        selected = st.multiselect(
            label="Candidate courses",
            options=candidate_options,
            format_func=lambda code: course_label(code, catalog),
            placeholder="Search course code or title...",
            key="candidate_course_picker",
            label_visibility="collapsed",
            wrap=True
        )
        st.caption(f"Showing {len(available)} courses offered in AY{year}, Semester {semester}.")
        sync_picker("required_course_picker", set(selected))
        required = st.multiselect(
            label="Must-include courses",
            options=sorted(selected),
            format_func=lambda code: course_label(code, catalog),
            help="These courses must appear in every generated timetable.",
            key="required_course_picker",
            wrap=True
        )

    return completed, selected, required

def rank_candidates(selected: list[str], catalog: dict, scope: str) -> list[str]:
    """Render the ranking widget and preserve valid existing preferences.

    Args:
        selected: Currently selected candidate course codes.
        catalog: Course metadata used to display course titles.
        scope: Academic year and semester identifier for the widget.

    Returns:
        Candidate course codes ordered from highest to lowest preference.
    """
    st.markdown("#### Rank candidate courses")
    st.caption("Drag the cards to reorder them. Top = highest priority.")
    if not selected:
        st.info("Select at least one candidate course to rank it.")
        st.session_state["ranking_current_order"] = []
        return []
    previous = st.session_state.get("ranking_current_order", [])
    ordered = [code for code in previous if code in selected]
    ordered.extend(code for code in selected if code not in ordered)
    # Reset the drag widget when its course set or academic period changes.
    signature = (scope, tuple(sorted(selected)))
    if st.session_state.get("ranking_signature") != signature:
        st.session_state["ranking_revision"] = st.session_state.get("ranking_revision", 0) + 1
        st.session_state["ranking_signature"] = signature
    revision = st.session_state["ranking_revision"]
    digest = hashlib.sha1(repr(signature).encode("utf-8")).hexdigest()[:16]
    labels = {course_label(code, catalog): code for code in ordered}
    sorted_labels = streamlit_sortables.sort_items(
        [course_label(code, catalog) for code in ordered], direction="vertical",
        custom_style=SORTABLE_STYLE, key=f"course_order_{digest}_{revision}",
    )
    # Preserve the last valid order while the component is initialising.
    if sorted_labels is None:
        ranked = ordered
    else:
        ranked = [labels[label] for label in sorted_labels if label in labels]
        if len(ranked) != len(ordered) or set(ranked) != set(ordered):
            st.warning("The ranking widget returned an incomplete order; keeping the last valid ranking.")
            ranked = ordered
    st.session_state["ranking_current_order"] = ranked
    return ranked

def render_solver_settings() -> dict:
    """Render solver controls and return their selected values."""
    first, second, third = st.columns(3)
    with first:
        count = st.number_input("Number of courses to take", min_value=1, max_value=20, value=5, step=1)
    with second:
        limit = st.number_input("Number of solutions", min_value=1, max_value=10, value=3, step=1)
    with third:
        seconds = st.number_input("Time limit per solve (seconds)", min_value=5, max_value=60, value=20, step=5)
    distinct = st.checkbox(
        label="Different course combinations only",
        value=True,
        help="Otherwise different tutorial allocations also count as different solutions."
    )
    return {
        "exact_num_courses": count,
        "max_solutions": limit,
        "time_limit": seconds,
        "distinct_course_sets": distinct
    }

def input_signature(inputs: dict) -> tuple:
    """Return a comparable signature of all inputs that affect a timetable."""
    return (
        inputs["academic_year"], inputs["semester"],
        tuple(sorted(model.normalise_course_codes(inputs["completed_courses"]))),
        tuple(inputs["candidate_courses"]), tuple(sorted(inputs["required_courses"])),
        inputs["exact_num_courses"], inputs["max_solutions"],
        inputs["time_limit"], inputs["distinct_course_sets"],
    )

def generate_and_store(inputs: dict) -> None:
    """Run the optimiser and store its result or error in session state.

    Args:
        inputs: Keyword arguments accepted by model.optimise_timetable.
    """
    # Clear the previous attempt before starting a new solver request.
    st.session_state.pop("planner_result", None)
    st.session_state.pop("planner_error", None)
    try:
        with st.spinner("Checking eligibility and optimising class groups..."):
            st.session_state["planner_result"] = model.optimise_timetable(**inputs, client=CachedNUSModsClient())
    except (ValueError, model.DataSourceError, RuntimeError) as error:
        st.session_state["planner_error"] = str(error)
    except Exception as error:
        # Show unexpected failures at the UI boundary so the page stays usable.
        st.session_state["planner_error"] = f"Unable to generate a timetable: {error}"

def show_solution(solution: dict) -> None:
    """Display selected courses, a NUSMods link, and solution optimality."""
    # List the selected courses in preference order.
    st.markdown("#### Selected courses")
    st.markdown("\n".join(
        f"{index}. {code} {solution['course_titles'].get(code, '')}"
        for index, code in enumerate(solution["courses"], start=1)
    ))

    # Open the chosen class allocations directly in NUSMods.
    st.link_button("Open this timetable in NUSMods ↗", solution["nusmods_url"])

    # Distinguish a proven optimum from a feasible solution found in time.
    if solution["proven_optimal"]:
        st.caption("CP-SAT model proved that this solution is optimal.")
    else:
        st.caption("CP-SAT model proved that this solution is feasible, but did not prove optimality within the time limit.")

def render_results(result: dict) -> None:
    """Display solutions, warnings, exclusions, and search diagnostics."""
    st.subheader("Results")
    for warning in result["warnings"]:
        st.warning(warning)
    if result["excluded"]:
        with st.expander(f"Excluded candidate courses ({len(result['excluded'])})"):
            for code, reasons in result["excluded"].items():
                st.markdown(f"**{code}** — {'; '.join(reasons)}")
    if result["solutions"]:
        st.success(f"Found {len(result['solutions'])} feasible timetable(s).")
        tabs = st.tabs([f"Solution {index}" for index in range(1, len(result["solutions"]) + 1)])
        for tab, solution in zip(tabs, result["solutions"]):
            with tab:
                show_solution(solution)
    else:
        if result["status"] == "UNKNOWN":
            st.warning("The search ended before a timetable was found. Try a longer time limit.")
        else:
            st.error("No feasible timetable found for the requested course count.")
        with st.expander("Why no timetable was found", expanded=True):
            st.text(result["diagnostics"])

def main() -> None:
    """Render the planner and handle input changes and generation requests."""
    configure_page()
    storage = LocalStorage()
    initialise_completed_courses(storage)
    year, semester = render_academic_settings()
    try:
        with st.spinner("Loading NUS course catalogue..."):
            catalog = cached_course_catalog(year)
    except (model.DataSourceError, ValueError) as error:
        st.error(f"Unable to load the NUSMods course catalogue for {year}: {error}")
        return
    completed, selected, required = render_course_pickers(catalog, year, semester, storage)
    candidates = rank_candidates(selected, catalog, scope=f"{year}:{semester}")

    # Collect the current selections and solver settings into one request.
    inputs = {"completed_courses": completed, "candidate_courses": candidates,
              "required_courses": required, "semester": semester, "academic_year": year,
              **render_solver_settings()}
    signature = input_signature(inputs)
    # Results from different inputs must not appear as current results.
    if st.session_state.get("planner_input_signature") != signature:
        st.session_state.pop("planner_result", None)
        st.session_state.pop("planner_error", None)
        st.session_state["planner_input_signature"] = signature
    if st.button("Generate timetables", type="primary", width="stretch"):
        generate_and_store(inputs)
    if "planner_error" in st.session_state:
        st.error(st.session_state["planner_error"])

    # Keep the latest results visible across reruns with unchanged inputs.
    result = st.session_state.get("planner_result")
    if result is not None:
        render_results(result)
    
    st.space("medium")
    st.caption("Source code on [GitHub](https://github.com/Ryanjoo18/timetable-tailor)", text_alignment="center")

if __name__ == "__main__":
    main()
