package api

import (
	"context"
	"net/http/httptest"
	"os/exec"
	"strings"
	"testing"
)

// The nightly demo restore (demo/restore.py, run in the server's image) through an edit link: it opens the link the way
// llms.txt says and replaces the plan with the demo, whose dates start at the coming Sunday.
func TestTheDemoIsRestoredThroughAnEditLink(t *testing.T) {
	python, err := exec.LookPath("python3")
	if err != nil {
		t.Skip("no python3")
	}
	e, kari := sharedOrg(t)
	srv := httptest.NewServer(e.h)
	defer srv.Close()
	link := e.link(kari, "spring", "edit")
	for range 2 { // and again the next night
		// the link's own address (as on the start page), sent to the server itself
		out, err := exec.Command(python, "../../demo/restore.py", "https://plan.example/s/"+link.Token, "--via", srv.URL).CombinedOutput()
		if err != nil || !strings.Contains(string(out), "restored /o/choir/p/spring") {
			t.Fatalf("restore.py: %v %s", err, out)
		}
	}
	r := e.as(kari, "POST", "/dutyplan.v1.SetupService/ListPeople", map[string]any{"org": "choir", "plan": "spring"})
	if !strings.Contains(string(r.body), `"Kari Test"`) || strings.Count(string(r.body), `"name"`) != 8 {
		t.Errorf("the demo's people: %s", r.body)
	}
	r = e.as(kari, "POST", "/dutyplan.v1.PlanService/ListEvents", map[string]any{"org": "choir", "plan": "spring"})
	if strings.Count(string(r.body), `"date"`) != 16 {
		t.Errorf("the demo's events: %s", r.body)
	}
	if got, _ := e.st.GetPlan(context.Background(), "choir", "spring"); got.Name != "Spring" {
		t.Errorf("the demo keeps the plan's name: %+v", got)
	}
}
