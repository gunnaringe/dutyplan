package store

import (
	"context"
	"database/sql"
	"encoding/json"
	"fmt"
	"strings"
	"unicode/utf8"
)

// A plan file (2026-12-03, the user: "make a import/export feature for a plan. That would allow someone to move to a self
// hosted solution."): a whole plan as one document, read by GetPlanFile and written by ImportPlan (a new plan) and
// RestorePlan (the same plan again, its address and links kept). It is a contract between servers that may run different
// builds, so it names things, never the database's columns: ids only mean something inside the file, and the order of a
// list is the order on the page. It carries the plan's people and tasks with their sections, ⚡ and choices, the
// combinations, the details rows, and per event its times, details, places, names set by hand or locked, selections,
// answers and notes, and the weights. Drafts (runs) and links are never in it.
//
// The proto (`PlanFile` in proto/dutyplan/v1/dutyplan.proto) mirrors these types field by field; a file is that message as
// JSON. A file from outside is checked as strictly as the calls that make the same things one by one.

const (
	PlanFileFormat  = "dutyplan.plan"
	PlanFileVersion = 1
)

type PlanFile struct {
	Format         string             `json:"format"`
	Version        int                `json:"version"`
	Name           string             `json:"name"`
	Weights        map[string]float64 `json:"weights"`
	PersonSections []FileSection      `json:"person_sections"`
	People         []FilePerson       `json:"people"`
	TaskSections   []FileSection      `json:"task_sections"`
	Tasks          []FileTask         `json:"tasks"`
	Combinations   []FileCombination  `json:"combinations"`
	Fields         []FileField        `json:"fields"`
	Events         []FileEvent        `json:"events"`
}

type FileSection struct {
	ID   int64  `json:"id"`
	Name string `json:"name"`
}

type FilePerson struct {
	ID         int64            `json:"id"`
	Name       string           `json:"name"`
	Proposable *bool            `json:"proposable,omitempty"` // left out: yes
	Section    int64            `json:"section"`              // 0: none
	Tasks      []FilePersonTask `json:"tasks"`
}

type FilePersonTask struct {
	Task  int64  `json:"task"`
	Level string `json:"level"` // good | poor
}

type FileTask struct {
	ID      int64  `json:"id"`
	Name    string `json:"name"`
	Planned *bool  `json:"planned,omitempty"` // left out: yes
	Section int64  `json:"section"`
}

type FileCombination struct {
	A     int64  `json:"a"`
	B     int64  `json:"b"`
	Level string `json:"level"` // cannot | practical
}

type FileField struct {
	ID     int64  `json:"id"`
	Name   string `json:"name"`
	Frozen bool   `json:"frozen"`
}

type FileEvent struct {
	Date       string          `json:"date"`
	StartTime  string          `json:"start_time"`
	EndTime    string          `json:"end_time"`
	Details    []FileDetail    `json:"details"`
	Places     []FilePlace     `json:"places"`
	Cells      []FileCell      `json:"cells"`
	Selections []FileSelection `json:"selections"`
	Answers    []FileAnswer    `json:"answers"`
}

type FileDetail struct {
	Field int64  `json:"field"`
	Value string `json:"value"`
}

type FilePlace struct {
	Task  int64 `json:"task"`
	Slots int   `json:"slots"`
}

// FileCell is a name set by hand (a person or a text) or a planner's name that was locked (a person).
type FileCell struct {
	Task   int64  `json:"task"`
	Person int64  `json:"person"` // 0: a text
	Label  string `json:"label"`
	Fills  int    `json:"fills"` // 0: one
	Locked bool   `json:"locked"`
}

type FileSelection struct {
	Task   int64   `json:"task"`
	People []int64 `json:"people"`
}

// FileAnswer is a person's answer for the event and their note on it; either may be empty.
type FileAnswer struct {
	Person int64  `json:"person"`
	Level  string `json:"level"` // never | poor | good | ""
	Note   string `json:"note"`
}

func yes(b *bool) bool { return b == nil || *b }

// ---- export ---------------------------------------------------------------------------------------------------------

// ExportPlan reads a whole plan as a file. Ids in the file are 1, 2, ... per kind, in the page's order.
func (s *Store) ExportPlan(ctx context.Context, orgSlug, planSlug string) (PlanFile, error) {
	f := PlanFile{Format: PlanFileFormat, Version: PlanFileVersion, Weights: map[string]float64{}}
	tx, err := s.db.BeginTx(ctx, &sql.TxOptions{ReadOnly: true}) // one consistent view
	if err != nil {
		return f, err
	}
	defer tx.Rollback()
	oid, pid, err := scope(ctx, tx, orgSlug, planSlug)
	if err != nil {
		return f, err
	}
	if err := tx.QueryRowContext(ctx, `SELECT name FROM plan WHERE id = ?`, pid).Scan(&f.Name); err != nil {
		return f, err
	}
	weights, err := getWeights(ctx, tx, oid, pid)
	if err != nil {
		return f, err
	}
	for k, v := range weights {
		n, ok := v.(float64)
		if !ok {
			return f, fmt.Errorf("weight %s is not a number", k)
		}
		f.Weights[k] = n
	}
	// each kind's database id -> its id in the file
	ids := map[string]map[int64]int64{}
	each := func(kind, query string, scan func(rows *sql.Rows) error) error {
		ids[kind] = map[int64]int64{}
		rows, err := tx.QueryContext(ctx, query, pid)
		if err != nil {
			return err
		}
		defer rows.Close()
		for rows.Next() {
			if err := scan(rows); err != nil {
				return err
			}
		}
		return rows.Err()
	}
	fileID := func(kind string, id int64) int64 {
		n := int64(len(ids[kind]) + 1)
		ids[kind][id] = n
		return n
	}
	ref := func(kind string, id sql.NullInt64) int64 { // 0 for none
		if !id.Valid {
			return 0
		}
		return ids[kind][id.Int64]
	}
	if err := each("person_section", `SELECT id, name FROM person_section WHERE plan_id = ? ORDER BY position, id`, func(r *sql.Rows) error {
		var x FileSection
		if err := r.Scan(&x.ID, &x.Name); err != nil {
			return err
		}
		x.ID = fileID("person_section", x.ID)
		f.PersonSections = append(f.PersonSections, x)
		return nil
	}); err != nil {
		return f, err
	}
	if err := each("task_section", `SELECT id, name FROM task_section WHERE plan_id = ? ORDER BY position, id`, func(r *sql.Rows) error {
		var x FileSection
		if err := r.Scan(&x.ID, &x.Name); err != nil {
			return err
		}
		x.ID = fileID("task_section", x.ID)
		f.TaskSections = append(f.TaskSections, x)
		return nil
	}); err != nil {
		return f, err
	}
	if err := each("task", `SELECT t.id, t.name, t.planned, t.section_id FROM task t LEFT JOIN task_section x ON x.id = t.section_id
		WHERE t.plan_id = ? ORDER BY COALESCE(x.position, -1), t.position, t.id`, func(r *sql.Rows) error {
		var x FileTask
		var planned bool
		var sec sql.NullInt64
		if err := r.Scan(&x.ID, &x.Name, &planned, &sec); err != nil {
			return err
		}
		x.ID, x.Planned, x.Section = fileID("task", x.ID), &planned, ref("task_section", sec)
		f.Tasks = append(f.Tasks, x)
		return nil
	}); err != nil {
		return f, err
	}
	people := map[int64]int{} // file id -> index
	if err := each("person", `SELECT p.id, p.name, p.proposable, p.section_id FROM person p LEFT JOIN person_section x ON x.id = p.section_id
		WHERE p.plan_id = ? ORDER BY x.position IS NOT NULL, x.position, p.position, p.id`, func(r *sql.Rows) error {
		x := FilePerson{Tasks: []FilePersonTask{}}
		var proposable bool
		var sec sql.NullInt64
		if err := r.Scan(&x.ID, &x.Name, &proposable, &sec); err != nil {
			return err
		}
		x.ID, x.Proposable, x.Section = fileID("person", x.ID), &proposable, ref("person_section", sec)
		people[x.ID] = len(f.People)
		f.People = append(f.People, x)
		return nil
	}); err != nil {
		return f, err
	}
	id := func(kind string, raw int64) int64 { return ids[kind][raw] }
	if err := each("person_task", `SELECT person_id, task_id, level FROM person_task WHERE plan_id = ? ORDER BY person_id, task_id`, func(r *sql.Rows) error {
		var p, t int64
		var level string
		if err := r.Scan(&p, &t, &level); err != nil {
			return err
		}
		i := people[id("person", p)]
		f.People[i].Tasks = append(f.People[i].Tasks, FilePersonTask{Task: id("task", t), Level: level})
		return nil
	}); err != nil {
		return f, err
	}
	if err := each("task_combination", `SELECT task_a, task_b, level FROM task_combination WHERE plan_id = ? ORDER BY task_a, task_b`, func(r *sql.Rows) error {
		var a, b int64
		var level string
		if err := r.Scan(&a, &b, &level); err != nil {
			return err
		}
		f.Combinations = append(f.Combinations, FileCombination{A: id("task", a), B: id("task", b), Level: level})
		return nil
	}); err != nil {
		return f, err
	}
	if err := each("plan_field", `SELECT id, name, frozen FROM plan_field WHERE plan_id = ? ORDER BY position, id`, func(r *sql.Rows) error {
		var x FileField
		if err := r.Scan(&x.ID, &x.Name, &x.Frozen); err != nil {
			return err
		}
		x.ID = fileID("plan_field", x.ID)
		f.Fields = append(f.Fields, x)
		return nil
	}); err != nil {
		return f, err
	}
	events := map[int64]int{} // database id -> index
	if err := each("event", `SELECT id, date, start_time, end_time FROM event WHERE plan_id = ? ORDER BY date, start_time, id`, func(r *sql.Rows) error {
		e := FileEvent{Details: []FileDetail{}, Places: []FilePlace{}, Cells: []FileCell{}, Selections: []FileSelection{}, Answers: []FileAnswer{}}
		var raw int64
		if err := r.Scan(&raw, &e.Date, &e.StartTime, &e.EndTime); err != nil {
			return err
		}
		events[raw] = len(f.Events)
		f.Events = append(f.Events, e)
		return nil
	}); err != nil {
		return f, err
	}
	ev := func(raw int64) *FileEvent { return &f.Events[events[raw]] }
	if err := each("event_field", `SELECT v.event_id, v.field_id, v.value FROM event_field v JOIN plan_field x ON x.id = v.field_id
		WHERE v.plan_id = ? ORDER BY v.event_id, x.position, x.id`, func(r *sql.Rows) error {
		var e, fl int64
		var value string
		if err := r.Scan(&e, &fl, &value); err != nil {
			return err
		}
		ev(e).Details = append(ev(e).Details, FileDetail{Field: id("plan_field", fl), Value: value})
		return nil
	}); err != nil {
		return f, err
	}
	if err := each("event_task", `SELECT event_id, task_id, slots FROM event_task WHERE plan_id = ? ORDER BY event_id, task_id`, func(r *sql.Rows) error {
		var e, t int64
		var slots int
		if err := r.Scan(&e, &t, &slots); err != nil {
			return err
		}
		ev(e).Places = append(ev(e).Places, FilePlace{Task: id("task", t), Slots: slots})
		return nil
	}); err != nil {
		return f, err
	}
	if err := each("manual_cell", `SELECT event_id, task_id, person_id, label, fills, locked FROM manual_cell WHERE plan_id = ? ORDER BY id`, func(r *sql.Rows) error {
		var e, t int64
		var p sql.NullInt64
		var label sql.NullString
		var c FileCell
		if err := r.Scan(&e, &t, &p, &label, &c.Fills, &c.Locked); err != nil {
			return err
		}
		c.Task, c.Person, c.Label = id("task", t), ref("person", p), label.String
		ev(e).Cells = append(ev(e).Cells, c)
		return nil
	}); err != nil {
		return f, err
	}
	if err := each("pool_member", `SELECT event_id, task_id, person_id FROM pool_member WHERE plan_id = ? ORDER BY event_id, task_id, id`, func(r *sql.Rows) error {
		var e, t, p int64
		if err := r.Scan(&e, &t, &p); err != nil {
			return err
		}
		sel := &ev(e).Selections
		if n := len(*sel); n == 0 || (*sel)[n-1].Task != id("task", t) {
			*sel = append(*sel, FileSelection{Task: id("task", t)})
		}
		last := &(*sel)[len(*sel)-1]
		last.People = append(last.People, id("person", p))
		return nil
	}); err != nil {
		return f, err
	}
	// answers and notes share their keys; a note stays when its answer is cleared
	if err := each("answer", `SELECT event_id, person_id, MAX(level), MAX(note) FROM (
			SELECT event_id, person_id, level, '' AS note FROM person_event WHERE plan_id = ?1
			UNION ALL SELECT event_id, person_id, '', note FROM answer_note WHERE plan_id = ?1)
		GROUP BY event_id, person_id ORDER BY event_id, person_id`, func(r *sql.Rows) error {
		var e, p int64
		var a FileAnswer
		if err := r.Scan(&e, &p, &a.Level, &a.Note); err != nil {
			return err
		}
		a.Person = id("person", p)
		ev(e).Answers = append(ev(e).Answers, a)
		return nil
	}); err != nil {
		return f, err
	}
	return f, nil
}

// ---- import ---------------------------------------------------------------------------------------------------------

// fileError is a file that does not fit; the message says where.
func fileError(format string, args ...any) error {
	return Invalid("file_invalid", nil, "the plan file does not fit: "+format, args...)
}

// checkFile checks a file as strictly as the calls that make the same things, and cleans it (trimmed names, combinations
// with a < b, a cell's fills). It needs no database: the limits per plan are checked here as well, since an import
// starts from an empty plan.
func checkFile(f *PlanFile) error {
	if f.Format != PlanFileFormat {
		return Invalid("file_format", nil, "not a plan file (format %q)", f.Format)
	}
	if f.Version != PlanFileVersion {
		return Invalid("file_version", map[string]any{"version": f.Version}, "this server reads plan files of version %d, not %d", PlanFileVersion, f.Version)
	}
	weights := map[string]any{}
	for k, v := range f.Weights {
		weights[k] = v
	}
	if _, err := cleanWeights(weights); err != nil {
		return err
	}
	switch {
	case len(f.People) > MaxPeoplePerPlan:
		return Invalid("too_many_people", map[string]any{"max": MaxPeoplePerPlan}, "at most %d people", MaxPeoplePerPlan)
	case len(f.Tasks) > MaxTasksPerPlan:
		return Invalid("too_many_tasks", map[string]any{"max": MaxTasksPerPlan}, "at most %d tasks", MaxTasksPerPlan)
	case len(f.Events) > MaxEventsPerPlan:
		return Invalid("too_many_events", map[string]any{"max": MaxEventsPerPlan}, "at most %d events", MaxEventsPerPlan)
	case len(f.Fields) > maxFieldsPerPlan:
		return Invalid("too_many_fields", map[string]any{"max": maxFieldsPerPlan}, "a plan can have at most %d details rows", maxFieldsPerPlan)
	case len(f.PersonSections) > maxSections || len(f.TaskSections) > maxSections:
		return Invalid("too_many_sections", map[string]any{"max": maxSections}, "at most %d sections", maxSections)
	}
	// names: cleaned, unique per kind; ids: positive, unique per kind
	known := map[string]map[int64]bool{}
	named := func(kind string, id int64, name *string, what string) error {
		if known[kind] == nil {
			known[kind] = map[int64]bool{}
		}
		if id <= 0 || known[kind][id] {
			return fileError("%s id %d is not positive or is used twice", kind, id)
		}
		known[kind][id] = true
		n, err := cleanName(*name, what)
		if err != nil {
			return err
		}
		*name = n
		return nil
	}
	unique := func(kind string, names []string) error {
		seen := map[string]bool{}
		for _, n := range names {
			if seen[n] {
				return fileError("two %ss are called %q", kind, n)
			}
			seen[n] = true
		}
		return nil
	}
	in := func(kind string, id int64) error {
		if !known[kind][id] {
			return fileError("there is no %s %d", kind, id)
		}
		return nil
	}
	section := func(kind string, id int64) error {
		if id == 0 {
			return nil
		}
		return in(kind, id)
	}
	var names []string
	for i := range f.PersonSections {
		if err := named("person section", f.PersonSections[i].ID, &f.PersonSections[i].Name, "name"); err != nil {
			return err
		}
		names = append(names, f.PersonSections[i].Name)
	}
	if err := unique("person section", names); err != nil {
		return err
	}
	names = nil
	for i := range f.TaskSections {
		if err := named("task section", f.TaskSections[i].ID, &f.TaskSections[i].Name, "name"); err != nil {
			return err
		}
		names = append(names, f.TaskSections[i].Name)
	}
	if err := unique("task section", names); err != nil {
		return err
	}
	names = nil
	for i := range f.Tasks {
		t := &f.Tasks[i]
		if err := named("task", t.ID, &t.Name, "name"); err != nil {
			return err
		}
		if err := section("task section", t.Section); err != nil {
			return err
		}
		names = append(names, t.Name)
	}
	if err := unique("task", names); err != nil {
		return err
	}
	names = nil
	for i := range f.People {
		p := &f.People[i]
		if err := named("person", p.ID, &p.Name, "name"); err != nil {
			return err
		}
		if err := section("person section", p.Section); err != nil {
			return err
		}
		takes := map[int64]bool{}
		for _, t := range p.Tasks {
			if err := in("task", t.Task); err != nil {
				return err
			}
			if t.Level != "good" && t.Level != "poor" {
				return Invalid("level_invalid", nil, "a task a person takes is good or poor")
			}
			if takes[t.Task] {
				return fileError("%s takes task %d twice", p.Name, t.Task)
			}
			takes[t.Task] = true
		}
		names = append(names, p.Name)
	}
	if err := unique("person", names); err != nil {
		return err
	}
	pairs := map[[2]int64]bool{}
	for i := range f.Combinations {
		c := &f.Combinations[i]
		if err := in("task", c.A); err != nil {
			return err
		}
		if err := in("task", c.B); err != nil {
			return err
		}
		if c.A == c.B {
			return Invalid("combination_self", nil, "a task cannot be combined with itself")
		}
		if c.Level != "cannot" && c.Level != "practical" {
			return Invalid("level_invalid", nil, "level must be cannot or practical")
		}
		if c.A > c.B {
			c.A, c.B = c.B, c.A
		}
		if pairs[[2]int64{c.A, c.B}] {
			return fileError("the tasks %d and %d are combined twice", c.A, c.B)
		}
		pairs[[2]int64{c.A, c.B}] = true
	}
	names = nil
	for i := range f.Fields {
		if err := named("details row", f.Fields[i].ID, &f.Fields[i].Name, "name"); err != nil {
			return err
		}
		names = append(names, f.Fields[i].Name)
	}
	if err := unique("details row", names); err != nil {
		return err
	}
	for i := range f.Events {
		if err := checkFileEvent(&f.Events[i], in); err != nil {
			return err
		}
	}
	return nil
}

func checkFileEvent(e *FileEvent, in func(kind string, id int64) error) error {
	if _, ok := parseISODate(e.Date); !ok {
		return Invalid("date_invalid", nil, "date must be YYYY-MM-DD")
	}
	start, end, err := cleanTimes(e.StartTime, e.EndTime)
	if err != nil {
		return err
	}
	e.StartTime, e.EndTime = start, end
	once := map[string]bool{}
	twice := func(what string, a, b any) error {
		k := fmt.Sprint(what, a, "/", b)
		if once[k] {
			return fileError("the event on %s has %s %v twice", e.Date, what, a)
		}
		once[k] = true
		return nil
	}
	for i := range e.Details {
		d := &e.Details[i]
		if err := in("details row", d.Field); err != nil {
			return err
		}
		d.Value = strings.TrimSpace(d.Value)
		if d.Value == "" || utf8.RuneCountInString(d.Value) > maxFieldValueRune || !validText(d.Value) {
			return Invalid("field_value_invalid", map[string]any{"max": maxFieldValueRune}, "a details value must be 1 to %d printable characters", maxFieldValueRune)
		}
		if err := twice("details row", d.Field, ""); err != nil {
			return err
		}
	}
	for _, p := range e.Places {
		if err := in("task", p.Task); err != nil {
			return err
		}
		if p.Slots < 1 || p.Slots > maxSlots {
			return Invalid("places_invalid", map[string]any{"max": maxSlots}, "places must be 1-%d", maxSlots)
		}
		if err := twice("places for task", p.Task, ""); err != nil {
			return err
		}
	}
	for i := range e.Cells {
		c := &e.Cells[i]
		if err := in("task", c.Task); err != nil {
			return err
		}
		c.Label = strings.TrimSpace(c.Label)
		if (c.Person != 0) == (c.Label != "") {
			return Invalid("cell_kind", nil, "give exactly one of person or text")
		}
		if c.Fills == 0 {
			c.Fills = 1
		}
		if c.Person != 0 {
			if err := in("person", c.Person); err != nil {
				return err
			}
			if c.Fills != 1 {
				return Invalid("cell_fills", nil, "places must be 1-50 (a person fills one)")
			}
		} else {
			label, err := cleanName(c.Label, "text")
			if err != nil {
				return err
			}
			c.Label = label
			if c.Locked {
				return Invalid("lock_text", nil, "only a person can be locked; a text is set by hand")
			}
		}
		if c.Fills < 1 || c.Fills > 50 {
			return Invalid("cell_fills", nil, "places must be 1-50 (a person fills one)")
		}
		if err := twice("the cell", c.Task, fmt.Sprint(c.Person, c.Label)); err != nil {
			return err
		}
	}
	for i := range e.Selections {
		sel := &e.Selections[i]
		if err := in("task", sel.Task); err != nil {
			return err
		}
		if len(sel.People) == 0 {
			return fileError("a selection on %s has nobody in it", e.Date)
		}
		var err error
		if sel.People, err = distinct(sel.People); err != nil {
			return err
		}
		for _, p := range sel.People {
			if err := in("person", p); err != nil {
				return err
			}
		}
		if err := twice("a selection for task", sel.Task, ""); err != nil {
			return err
		}
	}
	for i := range e.Answers {
		a := &e.Answers[i]
		if err := in("person", a.Person); err != nil {
			return err
		}
		switch a.Level {
		case "", "never", "poor", "good":
		default:
			return Invalid("level_invalid", nil, "a level is never, poor, good or empty")
		}
		a.Note = strings.TrimSpace(a.Note)
		if utf8.RuneCountInString(a.Note) > MaxNoteRunes || !validText(a.Note) {
			return Invalid("note_invalid", map[string]any{"max": MaxNoteRunes}, "a note must be at most %d printable characters", MaxNoteRunes)
		}
		if err := twice("an answer by", a.Person, ""); err != nil {
			return err
		}
	}
	return nil
}

// fillPlan writes a checked file into an empty plan.
func (s *Store) fillPlan(ctx context.Context, tx *sql.Tx, oid, pid int64, f PlanFile) error {
	weights := map[string]any{}
	for k, v := range f.Weights {
		weights[k] = v
	}
	clean, err := cleanWeights(weights)
	if err != nil {
		return err
	}
	b, err := json.Marshal(clean)
	if err != nil {
		return err
	}
	if _, err := tx.ExecContext(ctx, `UPDATE plan SET weights = ? WHERE org_id = ? AND id = ?`, string(b), oid, pid); err != nil {
		return err
	}
	now := s.stamp()
	ids := map[string]map[int64]int64{} // kind -> file id -> database id (ids are positive; 0: nothing refers to the row)
	insert := func(kind, query string, fileID int64, args ...any) (int64, error) {
		res, err := tx.ExecContext(ctx, query, append([]any{oid, pid}, args...)...)
		if err != nil {
			return 0, fmt.Errorf("import %s: %w", kind, err)
		}
		id, err := res.LastInsertId()
		if fileID > 0 {
			if ids[kind] == nil {
				ids[kind] = map[int64]int64{}
			}
			ids[kind][fileID] = id
		}
		return id, err
	}
	ref := func(kind string, fileID int64) any { // NULL for none
		if fileID == 0 {
			return nil
		}
		return ids[kind][fileID]
	}
	id := func(kind string, fileID int64) int64 { return ids[kind][fileID] }
	for i, x := range f.PersonSections {
		if _, err := insert("person section", `INSERT INTO person_section (org_id, plan_id, name, position, created_at) VALUES (?, ?, ?, ?, ?)`, x.ID, x.Name, i, now); err != nil {
			return err
		}
	}
	for i, x := range f.TaskSections {
		if _, err := insert("task section", `INSERT INTO task_section (org_id, plan_id, name, position, created_at) VALUES (?, ?, ?, ?, ?)`, x.ID, x.Name, i, now); err != nil {
			return err
		}
	}
	position := map[string]int{} // the next position per section
	next := func(key string) int { n := position[key]; position[key]++; return n }
	for _, x := range f.Tasks {
		if _, err := insert("task", `INSERT INTO task (org_id, plan_id, name, planned, position, section_id, created_at) VALUES (?, ?, ?, ?, ?, ?, ?)`,
			x.ID, x.Name, yes(x.Planned), next(fmt.Sprint("t", x.Section)), ref("task section", x.Section), now); err != nil {
			return err
		}
	}
	for _, x := range f.People {
		if _, err := insert("person", `INSERT INTO person (org_id, plan_id, name, proposable, position, section_id, created_at) VALUES (?, ?, ?, ?, ?, ?, ?)`,
			x.ID, x.Name, yes(x.Proposable), next(fmt.Sprint("p", x.Section)), ref("person section", x.Section), now); err != nil {
			return err
		}
		for _, t := range x.Tasks {
			if _, err := insert("person task", `INSERT INTO person_task (org_id, plan_id, person_id, task_id, level) VALUES (?, ?, ?, ?, ?)`,
				0, id("person", x.ID), id("task", t.Task), t.Level); err != nil {
				return err
			}
		}
	}
	for _, c := range f.Combinations {
		a, b := id("task", c.A), id("task", c.B)
		if a > b { // the file's order is not the database's
			a, b = b, a
		}
		if _, err := insert("combination", `INSERT INTO task_combination (org_id, plan_id, task_a, task_b, level) VALUES (?, ?, ?, ?, ?)`, 0, a, b, c.Level); err != nil {
			return err
		}
	}
	for i, x := range f.Fields {
		if _, err := insert("details row", `INSERT INTO plan_field (org_id, plan_id, name, position, frozen, created_at) VALUES (?, ?, ?, ?, ?, ?)`, x.ID, x.Name, i, x.Frozen, now); err != nil {
			return err
		}
	}
	for _, e := range f.Events {
		ev, err := insert("event", `INSERT INTO event (org_id, plan_id, date, start_time, end_time, created_at) VALUES (?, ?, ?, ?, ?, ?)`, 0, e.Date, e.StartTime, e.EndTime, now)
		if err != nil {
			return err
		}
		for _, d := range e.Details {
			if _, err := insert("details", `INSERT INTO event_field (org_id, plan_id, event_id, field_id, value) VALUES (?, ?, ?, ?, ?)`, 0, ev, id("details row", d.Field), d.Value); err != nil {
				return err
			}
		}
		for _, p := range e.Places {
			if _, err := insert("places", `INSERT INTO event_task (org_id, plan_id, event_id, task_id, slots) VALUES (?, ?, ?, ?, ?)`, 0, ev, id("task", p.Task), p.Slots); err != nil {
				return err
			}
		}
		for _, c := range e.Cells {
			var label any
			if c.Label != "" {
				label = c.Label
			}
			if _, err := insert("cell", `INSERT INTO manual_cell (org_id, plan_id, event_id, task_id, person_id, label, fills, locked, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)`,
				0, ev, id("task", c.Task), ref("person", c.Person), label, c.Fills, c.Locked, now); err != nil {
				return err
			}
		}
		for _, sel := range e.Selections {
			for _, p := range sel.People {
				if _, err := insert("selection", `INSERT INTO pool_member (org_id, plan_id, event_id, task_id, person_id) VALUES (?, ?, ?, ?, ?)`, 0, ev, id("task", sel.Task), id("person", p)); err != nil {
					return err
				}
			}
		}
		for _, a := range e.Answers {
			if a.Level != "" {
				if _, err := insert("answer", `INSERT INTO person_event (org_id, plan_id, person_id, event_id, level) VALUES (?, ?, ?, ?, ?)`, 0, id("person", a.Person), ev, a.Level); err != nil {
					return err
				}
			}
			if a.Note != "" {
				if _, err := insert("note", `INSERT INTO answer_note (org_id, plan_id, person_id, event_id, note) VALUES (?, ?, ?, ?, ?)`, 0, id("person", a.Person), ev, a.Note); err != nil {
					return err
				}
			}
		}
	}
	return nil
}

// ImportPlan makes a new plan of the organisation from a file, in one transaction; name is the new plan's (the file's own
// name when empty).
func (s *Store) ImportPlan(ctx context.Context, orgSlug, name string, f PlanFile) (Plan, error) {
	if err := checkFile(&f); err != nil {
		return Plan{}, err
	}
	if strings.TrimSpace(name) == "" {
		name = f.Name
	}
	name, err := cleanName(name, "name")
	if err != nil {
		return Plan{}, err
	}
	slug, err := slugFor(name)
	if err != nil {
		return Plan{}, err
	}
	p := Plan{Slug: slug, Name: name, CreatedAt: s.stamp()}
	err = s.write(ctx, func(tx *sql.Tx) error {
		oid, err := orgID(ctx, tx, orgSlug)
		if err != nil {
			return err
		}
		if err := atMost(ctx, tx, MaxPlansPerOrg, "plans", `SELECT COUNT(*) FROM plan WHERE org_id = ?`, oid); err != nil {
			return err
		}
		res, err := tx.ExecContext(ctx, `INSERT INTO plan (org_id, slug, name, created_at) VALUES (?, ?, ?, ?)`, oid, p.Slug, p.Name, p.CreatedAt)
		if isUnique(err) {
			return exists("plan", p.Slug)
		}
		if err != nil {
			return err
		}
		pid, err := res.LastInsertId()
		if err != nil {
			return err
		}
		return s.fillPlan(ctx, tx, oid, pid, f)
	})
	return p, err
}

// RestorePlan replaces everything in a plan with a file, in one transaction: its name, address and links stay; its drafts
// go (and the pin and «Remove unlocked» with them). Refused while a run is in progress.
func (s *Store) RestorePlan(ctx context.Context, orgSlug, planSlug string, f PlanFile) error {
	if err := checkFile(&f); err != nil {
		return err
	}
	return s.write(ctx, func(tx *sql.Tx) error {
		oid, pid, err := scope(ctx, tx, orgSlug, planSlug)
		if err != nil {
			return err
		}
		var name string
		var running int
		if err := tx.QueryRowContext(ctx, `SELECT name, (SELECT COUNT(*) FROM plan_run WHERE plan_id = plan.id AND status = 'running') FROM plan WHERE id = ?`, pid).Scan(&name, &running); err != nil {
			return err
		}
		if running > 0 {
			return Conflict("plan_busy", map[string]any{"name": name}, "plan %q has a run in progress", name)
		}
		// as DeletePlan, without the links and the plan itself
		for _, table := range []string{"plan_run", "event", "plan_field", "task_combination", "person_task", "person", "person_section", "task", "task_section"} {
			if _, err := tx.ExecContext(ctx, `DELETE FROM `+table+` WHERE org_id = ? AND plan_id = ?`, oid, pid); err != nil {
				return err
			}
		}
		if _, err := tx.ExecContext(ctx, `UPDATE plan SET draft_aside = 0 WHERE id = ?`, pid); err != nil {
			return err
		}
		return s.fillPlan(ctx, tx, oid, pid, f)
	})
}
