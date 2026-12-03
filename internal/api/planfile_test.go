package api

import (
	"encoding/json"
	"fmt"
	"strings"
	"testing"
)

const planSvcPath = "/dutyplan.v1.PlanService/"

// A plan goes out as a file and in again as JSON, the way a script or the nightly demo restore sends it: a member exports
// and imports; a link reaches its own plan (elsewhere it is signed out): a view link exports, an edit link also restores it, and neither makes plans.
// A file may be bigger than the other bulk writes.
func TestAPlanFileMovesThroughTheAPI(t *testing.T) {
	e, kari := sharedOrg(t)
	if r := e.as(kari, "POST", "/dutyplan.v1.SetupService/CreatePerson", map[string]any{"org": "choir", "plan": "autumn", "name": "Ola"}); r.code != 200 {
		t.Fatalf("person: %d %s", r.code, r.body)
	}
	var out struct {
		File map[string]any `json:"file"`
	}
	r := e.as(kari, "POST", planSvcPath+"GetPlanFile", map[string]any{"org": "choir", "plan": "autumn"})
	if r.code != 200 {
		t.Fatalf("export: %d %s", r.code, r.body)
	}
	r.json(&out)
	if out.File["format"] != "dutyplan.plan" || out.File["version"] != 1.0 || len(out.File["people"].([]any)) != 1 {
		t.Fatalf("the file: %s", r.body)
	}
	file := out.File

	if r := e.as(kari, "POST", planSvcPath+"ImportPlan", map[string]any{"org": "choir", "name": "Moved", "file": file}); r.code != 200 || !strings.Contains(string(r.body), `"slug":"moved"`) {
		t.Errorf("import: %d %s", r.code, r.body)
	}
	if r := e.as(kari, "POST", planSvcPath+"ImportPlan", map[string]any{"org": "choir", "name": "Moved again"}); r.code != 400 {
		t.Errorf("import without a file: %d %s", r.code, r.body)
	}
	bad := map[string]any{}
	for k, v := range file {
		bad[k] = v
	}
	bad["format"] = "something else"
	if r := e.as(kari, "POST", planSvcPath+"ImportPlan", map[string]any{"org": "choir", "name": "Odd", "file": bad}); r.code != 400 || !strings.Contains(string(r.body), "file_format") {
		t.Errorf("import of another file: %d %s", r.code, r.body)
	}

	_, view := e.open(e.link(kari, "spring", "view").Token)
	_, edit := e.open(e.link(kari, "spring", "edit").Token)
	restore := map[string]any{"org": "choir", "plan": "spring", "file": file}
	if r := e.as(view, "POST", planSvcPath+"GetPlanFile", map[string]any{"org": "choir", "plan": "spring"}); r.code != 200 {
		t.Errorf("a view link exports its plan: %d %s", r.code, r.body)
	}
	if r := e.as(view, "POST", planSvcPath+"RestorePlan", restore); r.code != 403 {
		t.Errorf("a view link restores: %d %s", r.code, r.body)
	}
	if r := e.as(edit, "POST", planSvcPath+"GetPlanFile", map[string]any{"org": "choir", "plan": "autumn"}); r.code != 401 {
		t.Errorf("a link exports another plan: %d %s", r.code, r.body)
	}
	if r := e.as(edit, "POST", planSvcPath+"RestorePlan", map[string]any{"org": "choir", "plan": "autumn", "file": file}); r.code != 401 {
		t.Errorf("a link restores another plan: %d %s", r.code, r.body)
	}
	if r := e.as(edit, "POST", planSvcPath+"ImportPlan", map[string]any{"org": "choir", "name": "By link", "file": file}); r.code != 401 {
		t.Errorf("a link makes a plan: %d %s", r.code, r.body)
	}
	if r := e.as(nil, "POST", planSvcPath+"GetPlanFile", map[string]any{"org": "choir", "plan": "autumn"}); r.code != 401 {
		t.Errorf("a stranger exports: %d %s", r.code, r.body)
	}
	if r := e.as(edit, "POST", planSvcPath+"RestorePlan", restore); r.code != 200 {
		t.Fatalf("an edit link restores its plan: %d %s", r.code, r.body)
	}
	if r := e.as(edit, "POST", "/dutyplan.v1.SetupService/ListPeople", map[string]any{"org": "choir", "plan": "spring"}); !strings.Contains(string(r.body), `"Ola"`) {
		t.Errorf("the restored plan: %s", r.body)
	}

	// a big file: 1000 events with a long details value and a long note each, above the 512 KB of the other bulk writes
	big := map[string]any{}
	for k, v := range file {
		big[k] = v
	}
	big["fields"] = []any{map[string]any{"id": 1, "name": "Theme"}}
	var evs []any
	for i := range 1000 {
		evs = append(evs, map[string]any{
			"date":    fmt.Sprintf("%04d-01-01", 2100+i),
			"details": []any{map[string]any{"field": 1, "value": strings.Repeat("d", 200)}},
			"answers": []any{map[string]any{"person": 1, "level": "good", "note": strings.Repeat("n", 300)}},
		})
	}
	big["events"] = evs
	body, _ := json.Marshal(map[string]any{"org": "choir", "plan": "spring", "file": big})
	if len(body) <= 512<<10 {
		t.Fatalf("the big file is only %d bytes", len(body))
	}
	if r := e.as(edit, "POST", planSvcPath+"RestorePlan", json.RawMessage(body)); r.code != 200 {
		t.Errorf("a big file: %d %.300s", r.code, r.body)
	}
}
