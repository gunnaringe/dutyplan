package store

import (
	"encoding/json"
	"errors"
	"strings"
	"testing"
)

// richForFile is makeRich plus what it lacks: a locked name, ⚡ off, someone the planner may not pick, a frozen details row,
// times, and a note without an answer.
func richForFile(t *testing.T, s *Store) rich {
	t.Helper()
	r := makeRich(t, s, "Club", "Autumn 2026")
	slug, plan := r.org.Slug, r.plan.Slug
	must := func(err error) {
		t.Helper()
		if err != nil {
			t.Fatal(err)
		}
	}
	evs, _ := s.ListEvents(ctx, slug, plan)
	must(s.SetLocks(ctx, slug, plan, []Lock{{Event: evs[1].ID, Task: r.sound.ID, Person: r.people[0].ID}}, true))
	extra, err := s.CreateTask(ctx, slug, plan, "Coffee")
	must(err)
	_, err = s.UpdateTask(ctx, slug, plan, extra.ID, TaskPatch{Planned: ptr(false)})
	must(err)
	_, err = s.UpdatePerson(ctx, slug, plan, r.people[1].ID, PersonPatch{Proposable: ptr(false)})
	must(err)
	f, err := s.AddField(ctx, slug, plan, "Leader")
	must(err)
	must(s.FreezeField(ctx, slug, plan, f.ID, true))
	must(s.SetFieldValue(ctx, slug, plan, evs[0].ID, f.ID, "Kari"))
	_, err = s.UpdateEvent(ctx, slug, plan, evs[0].ID, EventPatch{StartTime: ptr("10:00"), EndTime: ptr("12:30")})
	must(err)
	must(s.SetAnswerNote(ctx, slug, plan, evs[0].ID, r.people[1].ID, "Only the morning"))
	return r
}

func order(t *testing.T, s *Store, org, plan string) string {
	t.Helper()
	var out []string
	people, _ := s.ListPeople(ctx, org, plan)
	for _, p := range people {
		out = append(out, p.Name)
	}
	tasks, _ := s.ListTasks(ctx, org, plan)
	for _, x := range tasks {
		out = append(out, x.Name)
	}
	fields, _ := s.ListFields(ctx, org, plan)
	for _, x := range fields.Fields {
		out = append(out, x.Name)
	}
	ps, _ := s.ListSections(ctx, org, plan)
	ts, _ := s.ListSectionsOf(ctx, Tasks, org, plan)
	for _, x := range append(ps, ts...) {
		out = append(out, x.Name)
	}
	return strings.Join(out, ", ")
}

// A plan goes out as a file and comes back the same, as a new plan or over another one (2026-12-03, the user: "make a
// import/export feature for a plan. That would allow someone to move to a self hosted solution."), through JSON as on
// the wire. Names locked in the draft come along; drafts and links stay behind.
func TestAPlanFileGoesOutAndComesBackTheSame(t *testing.T) {
	s := open(t)
	r := richForFile(t, s)
	slug := r.org.Slug
	setup, table := planShape(t, s, slug, r.plan.Slug)
	if !strings.Contains(table, "true") || !strings.Contains(setup, "false") {
		t.Fatalf("the plan must have a locked name and something off:\n%s\n%s", setup, table)
	}
	f, err := s.ExportPlan(ctx, slug, r.plan.Slug)
	if err != nil {
		t.Fatal(err)
	}
	if f.Format != PlanFileFormat || f.Version != PlanFileVersion || f.Name != "Autumn 2026" {
		t.Errorf("the head of the file: %q %d %q", f.Format, f.Version, f.Name)
	}
	raw, _ := json.Marshal(f)
	var back PlanFile
	if err := json.Unmarshal(raw, &back); err != nil {
		t.Fatal(err)
	}

	// into a new plan, in another organisation (another server is the same as far as the file goes)
	other := mustOrg(t, s, "Elsewhere")
	p, err := s.ImportPlan(ctx, other.Slug, "", back)
	if err != nil {
		t.Fatal(err)
	}
	if p.Name != "Autumn 2026" || p.Slug != "autumn-2026" {
		t.Errorf("the imported plan: %+v", p)
	}
	gotSetup, gotTable := planShape(t, s, other.Slug, p.Slug)
	if gotSetup != setup || gotTable != table {
		t.Errorf("imported:\n%s\n%s\nwant\n%s\n%s", gotSetup, gotTable, setup, table)
	}
	if got, want := order(t, s, other.Slug, p.Slug), order(t, s, slug, r.plan.Slug); got != want {
		t.Errorf("the order: %s\nwant %s", got, want)
	}
	again, err := s.ExportPlan(ctx, other.Slug, p.Slug)
	if err != nil {
		t.Fatal(err)
	}
	if a, _ := json.Marshal(again); string(a) != string(raw) {
		t.Errorf("exported again:\n%s\nwant\n%s", a, raw)
	}
	if runs, _ := s.ListRuns(ctx, other.Slug, p.Slug, 10); len(runs) != 0 {
		t.Errorf("no drafts come along: %+v", runs)
	}
	// a name of its own; the same name again gets the address taken
	named, err := s.ImportPlan(ctx, other.Slug, "Spring 2027", back)
	if err != nil || named.Name != "Spring 2027" {
		t.Errorf("named: %+v %v", named, err)
	}
	if _, err := s.ImportPlan(ctx, other.Slug, "", back); !errors.Is(err, ErrConflict) {
		t.Errorf("the same address twice: %v", err)
	}

	// over the other plan of the first organisation: its name, address and links stay, its drafts go
	link, err := s.CreateLink(ctx, slug, r.other.Slug, "edit", "", 0, false, 0)
	if err != nil {
		t.Fatal(err)
	}
	if runs, _ := s.ListRuns(ctx, slug, r.other.Slug, 10); len(runs) == 0 {
		t.Fatal("the other plan must have drafts to lose")
	}
	if err := s.RestorePlan(ctx, slug, r.other.Slug, back); err != nil {
		t.Fatal(err)
	}
	gotSetup, gotTable = planShape(t, s, slug, r.other.Slug)
	if gotSetup != setup || gotTable != table {
		t.Errorf("restored:\n%s\n%s\nwant\n%s\n%s", gotSetup, gotTable, setup, table)
	}
	if got, _ := s.GetPlan(ctx, slug, r.other.Slug); got.Name != "Other plan" || got.DraftAside {
		t.Errorf("the restored plan keeps its name: %+v", got)
	}
	if runs, _ := s.ListRuns(ctx, slug, r.other.Slug, 10); len(runs) != 0 {
		t.Errorf("the drafts are gone: %+v", runs)
	}
	if links, _ := s.ListLinks(ctx, slug); len(links) != 1 || links[0].Token != link.Token {
		t.Errorf("the link stays: %+v", links)
	}
	// the first plan is untouched
	if a, b := planShapeJoined(t, s, slug, r.plan.Slug), setup+"\n"+table; a != b {
		t.Errorf("the plan exported from changed:\n%s", a)
	}
}

func planShapeJoined(t *testing.T, s *Store, org, plan string) string {
	a, b := planShape(t, s, org, plan)
	return a + "\n" + b
}

func TestRestoringIsRefusedWhileARunIsInProgress(t *testing.T) {
	s := open(t)
	r := makeRich(t, s, "Club", "Autumn 2026")
	f, err := s.ExportPlan(ctx, r.org.Slug, r.other.Slug)
	if err != nil {
		t.Fatal(err)
	}
	if _, err := s.CreateRun(ctx, r.org.Slug, r.plan.Slug, 9, 5, "h", []byte("{}"), []byte("{}")); err != nil {
		t.Fatal(err)
	}
	before := planShapeJoined(t, s, r.org.Slug, r.plan.Slug)
	if err := s.RestorePlan(ctx, r.org.Slug, r.plan.Slug, f); !errors.Is(err, ErrConflict) {
		t.Errorf("restored during a run: %v", err)
	}
	if after := planShapeJoined(t, s, r.org.Slug, r.plan.Slug); after != before {
		t.Errorf("a refused restore changed the plan:\n%s", after)
	}
}

// A file from outside is checked as strictly as the calls that make the same things one by one, and a refused file
// leaves nothing behind.
func TestAPlanFileThatDoesNotFitIsRefused(t *testing.T) {
	s := open(t)
	r := makeRich(t, s, "Club", "Autumn 2026")
	good, err := s.ExportPlan(ctx, r.org.Slug, r.plan.Slug)
	if err != nil {
		t.Fatal(err)
	}
	raw, _ := json.Marshal(good)
	fresh := func() PlanFile {
		var f PlanFile
		if err := json.Unmarshal(raw, &f); err != nil {
			t.Fatal(err)
		}
		return f
	}
	if len(good.Events) == 0 || len(good.Events[0].Places) == 0 || len(good.People) < 2 || len(good.Tasks) < 2 {
		t.Fatalf("the file must have something in it: %+v", good)
	}
	before := planShapeJoined(t, s, r.org.Slug, r.plan.Slug)
	for _, c := range []struct {
		code   string
		change func(f *PlanFile)
	}{
		{"file_format", func(f *PlanFile) { f.Format = "something else" }},
		{"file_version", func(f *PlanFile) { f.Version = 2 }},
		{"weight_unknown", func(f *PlanFile) { f.Weights["w_nothing"] = 1 }},
		{"weight_range", func(f *PlanFile) { f.Weights["w_fair"] = -5 }},
		{"name_invalid", func(f *PlanFile) { f.People[0].Name = " " }},
		{"name_invalid", func(f *PlanFile) { f.Tasks[0].Name = strings.Repeat("x", 81) }},
		{"file_invalid", func(f *PlanFile) { f.People[1].Name = f.People[0].Name }},
		{"file_invalid", func(f *PlanFile) { f.People[1].ID = f.People[0].ID }},
		{"file_invalid", func(f *PlanFile) { f.People[0].ID = 0 }},
		{"file_invalid", func(f *PlanFile) { f.People[0].Section = 99 }},
		{"file_invalid", func(f *PlanFile) { f.Tasks[0].Section = 99 }},
		{"file_invalid", func(f *PlanFile) {
			f.People[0].Tasks = append(f.People[0].Tasks, FilePersonTask{Task: 99, Level: "good"})
		}},
		{"level_invalid", func(f *PlanFile) { f.People[0].Tasks = []FilePersonTask{{Task: f.Tasks[0].ID, Level: "maybe"}} }},
		{"combination_self", func(f *PlanFile) { f.Combinations = []FileCombination{{A: 1, B: 1, Level: "cannot"}} }},
		{"level_invalid", func(f *PlanFile) { f.Combinations = []FileCombination{{A: 1, B: 2, Level: "standard"}} }},
		{"file_invalid", func(f *PlanFile) {
			f.Combinations = []FileCombination{{A: 1, B: 2, Level: "cannot"}, {A: 2, B: 1, Level: "practical"}}
		}},
		{"date_invalid", func(f *PlanFile) { f.Events[0].Date = "2026-02-30" }},
		{"end_not_after_start", func(f *PlanFile) { f.Events[0].StartTime, f.Events[0].EndTime = "12:00", "11:00" }},
		{"places_invalid", func(f *PlanFile) { f.Events[0].Places[0].Slots = 51 }},
		{"places_invalid", func(f *PlanFile) { f.Events[0].Places[0].Slots = 0 }},
		{"file_invalid", func(f *PlanFile) { f.Events[0].Places = append(f.Events[0].Places, f.Events[0].Places[0]) }},
		{"file_invalid", func(f *PlanFile) { f.Events[0].Places[0].Task = 99 }},
		{"field_value_invalid", func(f *PlanFile) {
			f.Fields = []FileField{{ID: 1, Name: "Theme"}}
			f.Events[0].Details = []FileDetail{{Field: 1, Value: strings.Repeat("x", 201)}}
		}},
		{"file_invalid", func(f *PlanFile) { f.Events[0].Details = []FileDetail{{Field: 42, Value: "x"}} }},
		{"cell_kind", func(f *PlanFile) { f.Events[0].Cells = []FileCell{{Task: 1, Person: 1, Label: "Guest"}} }},
		{"cell_kind", func(f *PlanFile) { f.Events[0].Cells = []FileCell{{Task: 1}} }},
		{"lock_text", func(f *PlanFile) { f.Events[0].Cells = []FileCell{{Task: 1, Label: "Guest", Locked: true}} }},
		{"cell_fills", func(f *PlanFile) { f.Events[0].Cells = []FileCell{{Task: 1, Person: 1, Fills: 2}} }},
		{"cell_fills", func(f *PlanFile) { f.Events[0].Cells = []FileCell{{Task: 1, Label: "Guests", Fills: 51}} }},
		{"file_invalid", func(f *PlanFile) { f.Events[0].Cells = []FileCell{{Task: 1, Person: 1}, {Task: 1, Person: 1}} }},
		{"file_invalid", func(f *PlanFile) { f.Events[0].Cells = []FileCell{{Task: 1, Person: 99}} }},
		{"file_invalid", func(f *PlanFile) { f.Events[0].Selections = []FileSelection{{Task: 1, People: []int64{99}}} }},
		{"file_invalid", func(f *PlanFile) { f.Events[0].Selections = []FileSelection{{Task: 1}} }},
		{"level_invalid", func(f *PlanFile) { f.Events[0].Answers = []FileAnswer{{Person: 1, Level: "maybe"}} }},
		{"note_invalid", func(f *PlanFile) { f.Events[0].Answers = []FileAnswer{{Person: 1, Note: strings.Repeat("x", 301)}} }},
		{"note_invalid", func(f *PlanFile) { f.Events[0].Answers = []FileAnswer{{Person: 1, Note: "a\x00b"}} }},
		{"file_invalid", func(f *PlanFile) {
			f.Events[0].Answers = []FileAnswer{{Person: 1, Level: "good"}, {Person: 1, Level: "poor"}}
		}},
		{"file_invalid", func(f *PlanFile) { f.Events[0].Answers = []FileAnswer{{Person: 99, Level: "good"}} }},
	} {
		f := fresh()
		c.change(&f)
		_, err := s.ImportPlan(ctx, r.org.Slug, "Imported", f)
		var coded *Coded
		if !errors.As(err, &coded) || coded.Code != c.code || !errors.Is(err, ErrInvalid) {
			t.Errorf("want %s, got %v", c.code, err)
		}
		f = fresh()
		c.change(&f)
		if err := s.RestorePlan(ctx, r.org.Slug, r.plan.Slug, f); !errors.As(err, &coded) || coded.Code != c.code {
			t.Errorf("restore: want %s, got %v", c.code, err)
		}
	}
	if plans, _ := s.ListPlans(ctx, r.org.Slug); len(plans) != 2 {
		t.Errorf("a refused file made a plan: %+v", plans)
	}
	if after := planShapeJoined(t, s, r.org.Slug, r.plan.Slug); after != before {
		t.Errorf("a refused restore changed the plan:\n%s", after)
	}
	// the limits of a plan hold for a file too
	MaxPeoplePerPlan = 1
	defer func() { MaxPeoplePerPlan = 1000 }()
	if _, err := s.ImportPlan(ctx, r.org.Slug, "Imported", fresh()); err == nil || !strings.Contains(err.Error(), "at most 1 people") {
		t.Errorf("more people than a plan may have: %v", err)
	}
}

// Every column of a table that belongs to a plan is either in the file or left out on purpose: a new one fails here until
// ExportPlan, fillPlan and the proto's PlanFile know about it.
func TestThePlanFileKnowsEveryColumnOfAPlan(t *testing.T) {
	s := open(t)
	known := map[string]string{ // table -> its columns; ids, org_id, plan_id and created_at are the server's own
		"answer_note":      "event_id note person_id",
		"event":            "date end_time start_time",
		"event_field":      "event_id field_id value",
		"event_task":       "event_id slots task_id",
		"manual_cell":      "event_id fills label locked person_id task_id",
		"person":           "name position proposable section_id",
		"person_event":     "event_id level person_id",
		"person_section":   "name position",
		"person_task":      "level person_id task_id",
		"plan_field":       "frozen name position",
		"pool_member":      "event_id person_id task_id",
		"task":             "name planned position section_id",
		"task_combination": "level task_a task_b",
		"task_section":     "name position",
		// never in a file: the drafts and the links
		"plan_run":   "error finished_at input_hash input_json output_json pinned seed snapshot_json started_at status time_limit",
		"share_link": "*",
	}
	for _, table := range tablesWith(t, s, "plan_id") {
		want, ok := known[table]
		if !ok {
			t.Errorf("the table %s belongs to a plan: put it in the plan file (planfile.go, the proto) and here", table)
			continue
		}
		if want == "*" {
			continue
		}
		rows, err := s.DB().Query(`SELECT name FROM pragma_table_info(?) WHERE name NOT IN ('id', 'org_id', 'plan_id', 'created_at') ORDER BY name`, table)
		if err != nil {
			t.Fatal(err)
		}
		var cols []string
		for rows.Next() {
			var c string
			rows.Scan(&c)
			cols = append(cols, c)
		}
		rows.Close()
		if got := strings.Join(cols, " "); got != want {
			t.Errorf("the columns of %s: %s\nthe plan file knows: %s", table, got, want)
		}
	}
	var cols []string
	rows, _ := s.DB().Query(`SELECT name FROM pragma_table_info('plan') ORDER BY name`)
	for rows.Next() {
		var c string
		rows.Scan(&c)
		cols = append(cols, c)
	}
	rows.Close()
	// name and weights are in the file; slug, draft_aside and created_at are the server's
	if got := strings.Join(cols, " "); got != "created_at draft_aside id name org_id slug weights" {
		t.Errorf("the columns of plan: %s: put a new one in the plan file", got)
	}
}
