# Timetable Tailor

## Introduction

Timetable Tailor helps NUS students select courses and generate timetables based on their preferences. It checks prerequisites against completed courses, considers semester availability, and prevents lesson and examination clashes.

Given a ranked list of candidate courses, the optimiser selects the requested number of courses. It first prioritises your course preferences, then minimises travel distance between consecutive physical lessons. You can compare alternative schedules and open each timetable directly in NUSMods.

## Motivation

I built Timetable Tailor to simplify my own course planning. I often consider more courses than I intend to take, but comparing the possible combinations requires checking prerequisites, semester availability, lesson timings and examination dates. The tool automates these checks so I can focus on choosing the courses I most want to study.

## How to use

1. Select the semester you are planning for.
2. Add the courses you have already completed.
3. Add **all courses you are considering** for that semester. You can include more courses than you intend to take; the optimiser will choose a feasible combination.
4. Rank the candidate courses from highest to lowest preference.
5. Mark any **must-include courses** that should appear in every solution.
6. Specify exactly how many courses you want to take and how many alternative timetables to generate.
7. Click **Generate timetables** to run the optimiser.
8. Compare the solutions and use the links to open them in NUSMods.

Comparison with existing tools:

| Feature | Timetable Tailor | [NUSMods' Timetable Optimiser](https://nusmods.com/) | [NUS Timetable Optimizer](https://nus-optimizer.com/) |
|---|---|---|---|
| Rank course preferences | ✅ | ❌ | ❌ |
| Limit workload | ✅ | ❌ | ✅ |
| Specify free days, start/end times and lunch | ❌ | ✅ | ✅ |
| Fix particular choices | ✅ | ✅ | ✅ |
| Checks that prerequisite are fulfilled | ✅ | ❌ | ❌ |
| Selects a subset of candidate courses | ✅ | ❌ | ❌ |
| Minimises travel distance | ✅ | ✅ | ❌ |
| Generates multiple alternative timetables | ✅ | ✅ | ❌ |
| Solving approach | Google OR-Tools CP-SAT | Beam search with a weighted scoring function | Microsoft Z3 SMT solver |
| Output | NUSMods timetable share links | Timetable, NUSMods timetable share link | Timetable, NUSMods timetable share link |

## How the model works

The optimiser uses the [Google OR-Tools CP-SAT model](https://developers.google.com/optimization/cp/cp_solver).
1. It checks that the user has satisfied prerequisites of the candidate courses, and the candidate courses are offered in the selected semester.
1. It selects the requested number of courses while maximising the user's preferences according to the user's ranking, ensuring that lessons and examinations do not clash.
1. Among solutions with the highest course preference score, the optimiser minimises the total travel distance between consecutive lessons.
1. It generates multiple feasible timetables for you to compare. The timetable links can be opened directly in NUSMods.

Google OR-Tools' CP-SAT solver finds values for integer or Boolean decision variables that satisfy a set of constraints.
You define the variables, their allowed values, the constraints, and optionally an objective to maximise or minimise.
Constraints must use integer coefficients; fractional coefficients can be converted by scaling.

CP-SAT combines constraint programming with Boolean satisfiability (SAT) techniques.
It uses constraints to narrow possible values, searches the remaining choices, and learns from contradictions to avoid repeating unsuccessful combinations.
With an objective, it searches for better solutions and attempts to prove that no better solution exists.

For example, consider the integer optimisation problem

```math
\begin{aligned}
\text{maximise}\quad & 3x+2y\\
\text{subject to}\quad & x+y\leq 4,\\
& x\leq 2,\\
& x,y\in\{0,1,2,3,4\}.
\end{aligned}
```

Its optimal solution is $x=2$, $y=2$, giving an objective value of $10$.

```python
from ortools.sat.python import cp_model

# define the model
model = cp_model.CpModel()
x = model.new_int_var(0, 4, "x")
y = model.new_int_var(0, 4, "y")
model.add(x + y <= 4)
model.add(x <= 2)
model.maximize(3 * x + 2 * y)

# define the solver
solver = cp_model.CpSolver()
status = solver.solve(model)

print("Status:", solver.status_name(status))
if status in (cp_model.OPTIMAL, cp_model.FEASIBLE):
    print("x =", solver.value(x))
    print("y =", solver.value(y))
    print("Objective =", solver.objective_value)
```

The returned status is one of: `OPTIMAL` (solution is optimal), `FEASIBLE` (solution is valid but optimality is not proven), `INFEASIBLE` (valid solution does not exist).

In this project, we formulate the timetable problem as a constraint optimisation problem: select the requested number of courses and their class groups, avoid clashes, then optimise course preferences and travel distance.

Let $\mathcal{C}$ be the set of eligible courses: those available in the selected semester whose prerequisites are satisfied by the user.
For each course $c\in\mathcal{C}$, define a Boolean variable

```math
x_c=
\begin{cases}
1 & \text{if course }c\text{ is selected},\\
0 & \text{otherwise}.
\end{cases}
```

For each course $c$, lesson type $t$, and available class group $g$, introduce a Boolean variable $y_{c,t,g}$ indicating whether that class group is selected.
Let $G_{c,t}$ be the set of available class groups for lesson type $t$ in course $c$.
A class group, such as Lecture 1 or Tutorial 02, may contain multiple meetings.

The model imposes the following constraints:

1. Select exactly $N$ courses:

   ```math
   \sum_{c\in\mathcal{C}}x_c=N.
   ```

2. For every course $c$ that must be included, impose $x_c=1$.

3. Choose exactly one class group per lesson type for each selected course:

   ```math
   \sum_{g\in G_{c,t}}y_{c,t,g}=x_c.
   ```

4. Prevent lesson clashes:
   Two meetings clash if they occur on the same weekday, share a teaching week, and have overlapping time intervals.
   For every pair of conflicting class groups $a,b$, impose

   ```math
   y_a+y_b\leq 1,
   ```

   where $y_a$ and $y_b$ denote the corresponding class-group selection variables.
   For any class group $a$ containing internal clashes, impose $y_a=0$.

5. Prevent examination clashes:
   For courses $c,d$ with overlapping examinations, impose

   ```math
   x_c+x_d\leq 1.
   ```

We optimise in two passes.
First, we solve

```math
\begin{aligned}
\text{maximise}\quad
& P=\sum_{c\in\mathcal{C}}p_cx_c\\
\text{subject to}\quad
& \sum_{c\in\mathcal{C}}x_c=N,\\
& x_c=1
&& \text{for every must-include course }c,\\
& \sum_{g\in G_{c,t}}y_{c,t,g}=x_c
&& \text{for every course }c\text{ and its lesson types }t,\\
& y_a+y_b\leq 1
&& \text{for every pair of conflicting class groups }a,b,\\
& y_a=0
&& \text{for every class group }a\text{ with internal clashes},\\
& x_c+x_d\leq 1
&& \text{for every pair of courses }c,d\text{ with exam clashes},\\
& x_c\in\{0,1\}
&& \text{for every }c\in\mathcal{C},\\
& y_{c,t,g}\in\{0,1\}
&& \text{for every }c,t\text{ and }g\in G_{c,t}.
\end{aligned}
```

Here, $p_c$ is the preference score assigned to course $c$, which is larger for courses ranked more highly by the user.
Having found the optimal preference score $P^*$ in the first pass, we then minimise the total travel distance $D$:

```math
\begin{aligned}
\text{minimise}\quad & D\\
\text{subject to}\quad & P=P^*,\\
& \text{all timetable constraints from the first pass}.
\end{aligned}
```

After solving, the solver assigns each Boolean variable either $0$ or $1$, so we read these assignments to recover the selected courses and class groups.

## Dataset

Course data is retrieved from the [NUSMods API](https://api.nusmods.com/).