# NUS Course Selection & Timetable Optimiser

## Introduction

I built this project to solve my own problem of planning NUS courses and creating a timetable that satisfies my academic requirements.
When selecting courses, I need to consider my completed prerequisites, preferred modules, semester availability, timetable clashes, and examination conflicts. 
Manually checking all these constraints is rather time-consuming.
Developing this solver allows me to automate this process using constraint programming.

## How the model works

The program retrieves candidate module data from [NUSMods API](https://api.nusmods.com/). 
It then checks whether each module is offered in the selected semester and whether its prerequisites are satisfied.

The program groups lecture, tutorial, laboratory and other timetable lessons by class number. It then identifies timetable clashes, including clashes that occur only during overlapping teaching weeks. Examination clashes are also detected when examination data is available.

For every candidate module, the solver creates a Boolean variable indicating whether the module is selected. It also creates variables for possible lesson-group assignments.
The CP-SAT model enforces the following constraints:
1. Exactly `N` modules must be selected.
2. A selected module must receive one class group for each lesson type.
3. Conflicting lesson groups cannot both be selected.
4. Conflicting examinations cannot both be selected.
5. The objective maximises the total preference score of the selected modules.

## Running the notebook

1. Install the required dependencies.
2. Open `main.ipynb` and run the cells from top to bottom. The notebook includes an example run near the end.
3. Candidate modules are treated as being listed in decreasing order of preference. The notebook downloads the relevant course data for the automatically determined academic year, filters ineligible modules, builds the CP-SAT model and displays the selected result.