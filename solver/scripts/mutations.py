"""Mutation check: break one rule at a time (the planner in Python and the app in Go) and see that at least one test fails.

    mise run mutations                 all (about 7 min); quiet on success
    mise run mutations -- --only selection    only those with «selection» in the name
    mise run mutations -- --list       show the names
    mise run mutations -- --changed-since origin/main
                                       only those whose file changed since that commit, and those added or changed in this
                                       list (what CI runs on a pull request; main gets them all). Every pattern is still
                                       checked to exist (OUTDATED), which costs nothing.

Prints only what needs action: mutations that survived (a test is missing), patterns that no longer
exist (OUTDATED) and mutations that cannot be run. Ends with one summary line.
The Go mutations run in parallel, each in its own copy of the Go sources in a temporary folder (the repo is not touched); the Python mutations
run in the repo while they go. The Python files are always restored; backups are in solver/.mutation-backup/ while it is going on.
"""

from __future__ import annotations

import argparse
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent  # solver/
REPO = ROOT.parent
BACKUP = ROOT / ".mutation-backup"
MODEL = "solver/dutyplan_solver/model.py"
TESTS = ["tests/test_rules.py", "tests/test_random.py", "tests/test_fixture.py"]  # fastest first, so that -x stops early

# (name, pattern in model.py, replacement). The pattern is replaced only the first time it occurs.
PY_MUTATIONS: list[tuple[str, str, str]] = [
    ("cannot-be-combined is ignored", "m.add(a + b <= 1)", "pass"),
    ("never on an event is ignored", 'if self.date_level(p, t, d) == "never":', "if False:"),
    ("not taking part in the task is ignored", "if t not in self.task_level.get(p, {}):", "if False:"),
    ("never on a task is ignored", 'if self.task_level[p][t] == "never":', "if False:"),
    ("a person who cannot be proposed", "if not self.person_proposable[p]:", "if False:"),
    ("a selection does not apply to people", "if pool is not None and p not in pool:", "if False:"),
    ("practical and preferred are ignored", 'obj.append((SCALE * prm["w_combo"][level] * times, both))', "pass"),
    ("preferences are ignored", 'w = prm["w_task"][pb.task_level[p][t]] + prm["w_date"][pb.date_level(p, t, d)]', "w = 0"),
    ("stability for people", "if (p, t, d) in pb.previous:", "if False:"),
    ("history overall", "hist = {p: pb.history_total.get(p, 0) for p in persons}", "hist = {p: 0 for p in persons}"),
    ("history per task", "h_t = {p: pb.history_task.get(p, {}).get(t, 0) for p in cand}", "h_t = {p: 0 for p in cand}"),
    ("even distribution off", "m.add(under >= lo_t - load)", "m.add(under >= 0)"),
    ("distribution per task is the main term again", '"w_task_fair": 0,', '"w_task_fair": 10,'),
    ("overall distribution is off by default", '"w_fair": 10,', '"w_fair": 0,'),
    # (the worst-deviation terms w_fair_range and w_task_range are secondary: changing them alone does not change the outcome, so no mutation for them.)
    ("an empty place is cheap", 'obj.append((-SCALE * prm["w_unfilled"], u))', "pass"),
    ("a manual choice does not win", "m.add(v == 1)  # manuelt valg vinner over filtrene", "pass"),
]

# The Go app: (name, file from the repo root, pattern, replacement). The tenant guards first: they matter most not to lose.
GO_MUTATIONS: list[tuple[str, str, str, str]] = [
    # the stream: every write that went through, and the end of a run, is announced to the organisation's open pages (2026-11-20)
    ("live: a write is not announced", "internal/api/procs.go", "s.hub.publish(m.GetOrg(), c)", "_, _ = m, c"),
    ("live: the procedure of a change is dropped", "internal/api/procs.go", "Proc: procName(name)}", "Proc: \"\"}"),
    ("live: two different changes keep one's procedure", "internal/api/stream.go", "m.Proc, m.Plan = \"\", \"\"", "_ = old"),
    ("live: the end of a run names no plan", "internal/api/api.go", "change{Proc: \"RunFinished\", Plan: plan}", "change{Proc: \"RunFinished\"}"),
    ("live: a refused write is announced", "internal/api/procs.go", "if err != nil || !p.write || p.scope == scopeNone {", "if !p.write || p.scope == scopeNone {"),
    ("live: reading is announced", "internal/api/procs.go", "if err != nil || !p.write || p.scope == scopeNone {", "if err != nil || p.scope == scopeNone {"),
    ("live: a stream hears another organisation", "internal/api/stream.go", "ch, cancel, ok := s.hub.subscribe(org)", "ch, cancel, ok := s.hub.subscribe(\"org-a\")"),
    ("live: the origin of a change is dropped", "internal/api/procs.go", "change{Origin: req.Header().Get(clientHeader),", "change{Origin: \"\","),
    ("live: two tabs' changes keep the first's origin", "internal/api/stream.go", "m.Origin = \"\"", "_ = old"),
    ("live: the end of a run is not announced", "internal/planner/service.go", "fn(orgSlug, planSlug)", "_ = fn"),
    ("live: the streams stay open at shutdown", "internal/api/stream.go", "close(h.done)", "_ = h.done"),
    ("live: the server's write timeout cuts the stream", "internal/api/stream.go", "_ = rc.SetWriteDeadline(time.Time{})", "_ = rc"),
    ("live: the stream is never pinged", "internal/api/stream.go", "if !send(\": ping\\n\\n\") {", "if false {"),
    # signing in (OpenID Connect) and who may do what (2026-11-22)
    # the gate reads org, plan and id from a binary body (the page's) as from JSON
    ("access: the gate reads nothing from a binary body", "internal/api/procs.go", "peek.Org, peek.Plan, peek.ID = peekBinary(r.URL.Path, raw)", "_ = peekBinary"),
    ("access: the gate reads no org from a binary body", "internal/api/procs.go", "org = v.String()", "_ = v"),
    ("access: the gate reads no plan from a binary body", "internal/api/procs.go", "plan = v.String()", "_ = v"),
    ("access: the gate reads no id from a binary body", "internal/api/procs.go", "id = float64(v.Int()) // as JSON numbers are", "_ = v"),
    ("API: reflection lists no services", "internal/api/reflect.go", "func() []string { return names }", "func() []string { return names[:0] }"),
    ("API: reflection answers without the comments", "internal/api/reflect.go", "return names }),\n\t\tgrpcreflect.WithDescriptorResolver(schema))", "return names }))"),
    ("access: the organisation list is everyone's", "internal/api/org.go", "orgs, err = s.st.ListOrgsOf(ctx, u.ID)", "_ = u\n\t\torgs, err = s.st.ListOrgs(ctx)"),
    ("access: the API is open without a session", "internal/api/procs.go", "case !signedIn:\n\t\treturn g, errSignedOut", "case !signedIn:\n\t\treturn g, nil"),
    ("access: anyone signed in reaches every organisation", "internal/api/procs.go", "default:\n\t\treturn g, errNotFound", "default:\n\t\treturn g, nil"),
    ("access: a member deletes the organisation", "internal/api/procs.go", "\tsvc + \"OrgService/DeleteOrg\":     {scope: scopeOrg, write: true, admin: true, link: true},", "\tsvc + \"OrgService/DeleteOrg\":     {scope: scopeOrg, write: true, admin: false, link: true},"),
    ("access: a member renames the organisation", "internal/api/procs.go", "\tsvc + \"OrgService/RenameOrg\":     {scope: scopeOrg, write: true, admin: true, link: true},", "\tsvc + \"OrgService/RenameOrg\":     {scope: scopeOrg, write: true, admin: false, link: true},"),
    # share links and members (2026-11-22)
    ("share: a view link writes", "internal/api/procs.go", "return l.Level == store.LevelEdit && !p.admin", "return !p.admin"),
    ("share: a link renames the organisation", "internal/api/procs.go", "return l.Level == store.LevelEdit && !p.admin", "return l.Level == store.LevelEdit"),
    ("share: a plan link reaches the other plans", "internal/api/procs.go", "return planSlug == l.Plan", "return true"),
    ("share: a link reaches the members and links", "internal/api/procs.go", "if l.Plan == \"\" || !p.link {", "if l.Plan == \"\" {"),
    ("share: a link opens another organisation", "internal/api/procs.go", "if l.Org != orgSlug {\n\t\t\tcontinue", "if false {\n\t\t\tcontinue"),
    ("share: a member makes invitations", "internal/api/org.go", "if b.Level == store.LevelJoin && !s.admin(ctx) {", "if false {"),
    ("share: a member deletes invitations", "internal/api/org.go", "if l.ID == id && l.Level == store.LevelJoin {", "if l.ID == id && l.Level == \"none\" {"),
    # answer links (2026-11-23): read, and set anyone's answers and notes in the link's plan, nothing else
    ("answer: an answer link cannot answer", "internal/api/procs.go", "\tif l.Level == store.LevelAnswer {\n\t\treturn p.answer\n\t}\n", ""),
    ("answer: an answer link writes anything", "internal/api/procs.go", "\t\treturn p.answer\n", "\t\treturn true\n"),
    ("answer: an answer link writes many answers at once", "internal/api/procs.go", "\tsvc + \"PlanService/SetAnswers\":       {scope: scopePlan, write: true, link: true, big: true},", "\tsvc + \"PlanService/SetAnswers\":       {scope: scopePlan, write: true, link: true, big: true, answer: true},"),
    ("answer: an answer link writes notes only", "internal/api/procs.go", "\tsvc + \"PlanService/SetAvailability\": {scope: scopePlan, write: true, link: true, answer: true},", "\tsvc + \"PlanService/SetAvailability\": {scope: scopePlan, write: true, link: true},"),
    ("answer: an answer link cannot set the tasks a person takes", "internal/api/procs.go", "\"PlanService/SetPersonTask\":    {scope: scopePlan, write: true, link: true, answer: true},", "\"PlanService/SetPersonTask\":    {scope: scopePlan, write: true, link: true},"),
    ("answer: an answer link cannot take a task off a person", "internal/api/procs.go", "\"PlanService/RemovePersonTask\": {scope: scopePlan, write: true, link: true, answer: true},", "\"PlanService/RemovePersonTask\": {scope: scopePlan, write: true, link: true},"),
    ("per plan: a person's task is stored under another plan", 'internal/store/preferences.go', 'level = excluded.level`, oid, pid, personID, taskID, level)', 'level = excluded.level`, oid, pid+1, personID, taskID, level)'),
    ("per plan: the table lists every plan's task choices", "internal/store/table.go", "FROM person_task WHERE org_id = ? AND plan_id = ? ORDER BY", "FROM person_task WHERE org_id = ? AND ? > 0 ORDER BY"),
    ("per plan: the planner gets every plan's task choices", "internal/store/planning_data.go", "FROM person_task WHERE org_id = ? AND plan_id = ?`", "FROM person_task WHERE org_id = ? AND ? > 0`"),
    ('per plan: removing a task removes it for everyone in the plan', 'internal/store/preferences.go', 'DELETE FROM person_task WHERE plan_id = ? AND person_id = ? AND task_id = ?', 'DELETE FROM person_task WHERE plan_id = ? AND ? > 0 AND task_id = ?'),
    ("copy: a new plan starts with nobody's tasks", 'internal/store/copyplan.go', '{table: "person_task", cols: []string{"person_id", "task_id", "level"}, remap: map[string]string{"person_id": "person", "task_id": "task"}},', '{table: "person_task", cols: []string{"person_id", "task_id", "level"}, remap: map[string]string{"person_id": "person", "task_id": "task"}, where: "0"},'),
    ('copy: a new plan copies the plan before it, not the one named', 'internal/store/store.go', 'return copyPlan(ctx, tx, oid, from, pid, in.Table)', 'return copyPlan(ctx, tx, oid, pid-1, pid, in.Table)'),
    ("delete plan: the plan's people are kept", 'internal/store/manage.go', '[]string{"plan_run", "event", "plan_field", "share_link", "task_combination", "person_task", "person", "person_section", "task", "task_section"}', '[]string{"plan_run", "event", "plan_field", "share_link", "task_combination", "person_task", "person_section", "task", "task_section"}'),
    ("answer: an answer link writes answers only", "internal/api/procs.go", "\tsvc + \"PlanService/SetNote\":         {scope: scopePlan, write: true, link: true, answer: true},", "\tsvc + \"PlanService/SetNote\":         {scope: scopePlan, write: true, link: true},"),
    ("answer: the narrower link wins", "internal/api/procs.go", "return linkRank[a.Level] > linkRank[b.Level]", "return linkRank[a.Level] < linkRank[b.Level]"),
    ("answer: no answer links can be made", "internal/store/links.go", "level != LevelView && level != LevelAnswer &&", "level != LevelView &&"),
    # task sections (2026-11-23): headings for tasks, only placement; tasks without one first, then each section's
    ("tasksect: the tasks ignore the sections' order", "internal/store/setup.go", "ORDER BY COALESCE(x.position, -1), t.position, t.id", "ORDER BY t.position, t.id"),
    ("tasksect: a move without a section leaves it", "internal/store/sections.go", "\t\tto := was.Int64\n", "\t\tto := int64(0)\n"),
    ("tasksect: a task goes into another organisation's section", 'internal/store/sections.go', '\t\tif to != 0 {\n\t\t\tif _, err := sectionName(ctx, tx, Tasks, pid, to); err != nil {', '\t\tif false {\n\t\t\tif _, err := sectionName(ctx, tx, Tasks, pid, to); err != nil {'),
    ('tasksect: a new task ignores its section', 'internal/store/setup.go', 'oid, pid, t.Name, t.Planned, n, sectionScope(section)[0], s.stamp())', 'oid, pid, t.Name, t.Planned, n, nil, s.stamp())'),
    ("tasksect: a task is made in another organisation's section", 'internal/store/setup.go', '\t\tif section != 0 {\n\t\t\tif _, err := sectionName(ctx, tx, Tasks, pid, section); err != nil {', '\t\tif false {\n\t\t\tif _, err := sectionName(ctx, tx, Tasks, pid, section); err != nil {'),
    ("tasksect: the task sections are the people's", 'internal/api/setup.go', 'v, err := s.listSections(ctx, store.Tasks, req.Msg.Org, req.Msg.Plan)', 'v, err := s.listSections(ctx, store.People, req.Msg.Org, req.Msg.Plan)'),
    ('tasksect: deleting a task leaves a gap in its section', 'internal/store/setup.go', 'return renumber(ctx, tx, "task", pid, sectionScope(section.Int64), 0, 0)', 'return renumber(ctx, tx, "task", pid, sectionScope(0), 0, 0)'),
    ("tasksect: a task moved out leaves a gap", "internal/store/sections.go", "\t\tif was.Int64 != to { // close the gap where the task was", "\t\tif false { // close the gap where the task was"),
    # frozen details rows (2026-11-23): kept, per row, through a rename; an unknown row is 404
    ("frozen: freezing is not kept", "internal/store/table.go", "`UPDATE plan_field SET frozen = ? WHERE id = ? AND org_id = ? AND plan_id = ?`, frozen,", "`UPDATE plan_field SET frozen = ? WHERE id = ? AND org_id = ? AND plan_id = ?`, false,"),
    ("frozen: freezing one row freezes them all", "internal/store/table.go", "`UPDATE plan_field SET frozen = ? WHERE id = ? AND org_id = ? AND plan_id = ?`, frozen, id, oid, pid)", "`UPDATE plan_field SET frozen = ? WHERE id != ? OR (org_id = ? AND plan_id = ?)`, frozen, id, oid, pid)"),
    ("frozen: a rename unfreezes", "internal/store/table.go", "Position: old.Position, Frozen: old.Frozen}", "Position: old.Position}"),
    ("frozen: an unknown row is frozen", "internal/store/table.go", "\t\tif _, err := getField(ctx, tx, oid, pid, id); err != nil {\n\t\t\treturn err\n\t\t}\n\t\t_, err = tx.ExecContext(ctx, `UPDATE plan_field SET frozen", "\t\t_, err = tx.ExecContext(ctx, `UPDATE plan_field SET frozen"),
    ("share: a view or edit link to the whole organisation", "internal/store/links.go", "if level != LevelJoin && planSlug == \"\" {", "if false {"),
    ("share: an editor changes members", "internal/api/procs.go", "\tsvc + \"OrgService/SetMemberRole\": {scope: scopeOrg, write: true, admin: true},", "\tsvc + \"OrgService/SetMemberRole\": {scope: scopeOrg, write: true, admin: false},"),
    ("share: nobody may leave", "internal/api/procs.go", "!(p.self && self == u.ID)", "!(false && self == u.ID)"),
    ("share: a link that ran out works", "internal/store/links.go", "WHERE (l.expires_at IS NULL OR l.expires_at > ?) AND", "WHERE (? != '') AND"),
    ("share: the last admin can go", "internal/store/links.go", "if admins < 2 {", "if false {"),
    ("share: an invitation lowers an admin to member", "internal/store/links.go", "ON CONFLICT DO NOTHING`", "ON CONFLICT DO UPDATE SET role = 'member'`"),
    ("share: an invitation lets in without signing in", "internal/api/access.go", "\t\tu, ok := s.auth.user(r)\n\t\tif !ok {", "\t\tu, ok := s.auth.user(r)\n\t\tif ok && !ok {"),
    ("share: a plan link's stream hears the other plans", "internal/api/access.go", "return c.Plan == g.plan", "return c.Plan == g.plan || c.Plan != g.plan"),
    ('share: links stay when the plan is deleted', 'internal/store/manage.go', '"plan_field", "share_link", "task_combination"', '"plan_field", "task_combination"'),
    ("limits: the cap is one more than it says", "internal/store/limits.go", "if n >= max {", "if n > max {"),
    ("limits: owning organisations has no cap", "internal/store/access.go", "MaxOwnedOrgs, \"orgs\", `SELECT COUNT(*) FROM membership WHERE user_id = ? AND role = 'admin'`", "MaxOwnedOrgs, \"orgs\", `SELECT 0 WHERE ? != 0`"),
    ("limits: owned organisations counted across everyone", "internal/store/access.go", "FROM membership WHERE user_id = ? AND role = 'admin'`", "FROM membership WHERE user_id != ? AND role = 'admin'`"),
    ("limits: events counted across plans", "internal/store/events.go", "`SELECT COUNT(*) FROM event WHERE plan_id = ?`, pid", "`SELECT COUNT(*) FROM event WHERE plan_id != ?`, pid"),
    ("limits: links have no cap", "internal/store/links.go", "if err := atMost(ctx, tx, MaxLinksPerOrg,", "if err := atMost(ctx, tx, 1<<30,"),
    ('limits: tasks have no cap', 'internal/store/setup.go', 'if n >= MaxTasksPerPlan {', 'if false {'),
    ("limits: plans have no cap", "internal/store/store.go", "if err := atMost(ctx, tx, MaxPlansPerOrg,", "if err := atMost(ctx, tx, 1<<30,"),
    ('limits: people have no cap', 'internal/store/store.go', 'if err := atMost(ctx, tx, MaxPeoplePerPlan,', 'if err := atMost(ctx, tx, 1<<30,'),
    ('copy: the table is never copied', 'internal/store/copyplan.go', '\tif table {\n\t\tspecs = append(', '\tif false {\n\t\tspecs = append('),
    ('copy: the weights stay behind', 'internal/store/copyplan.go', 'WHERE id = ?`, from, to); err != nil {', 'WHERE id = ?`, to, to); err != nil {'),
    ("copy: the planner's locked names come along", 'internal/store/copyplan.go', 'where: "locked = 0"', 'where: "1"'),
    ("copy: the people's sections are not mapped", 'internal/store/copyplan.go', 'if through, ok := c.remap[c.cols[i]]; ok && v != nil {', 'if through, ok := c.remap[c.cols[i]]; ok && v != nil && c.table != "person" {'),
    ('copy: the answers stay behind', 'internal/store/copyplan.go', '{table: "person_event", cols:', '{table: "person_event", where: "0", cols:'),
    ('copy: a new plan ignores the plan it was asked to copy', 'internal/api/plan.go', 'store.NewPlan{Name: req.Msg.Name, From: req.Msg.From}', 'store.NewPlan{Name: req.Msg.Name}'),
    ('copy: a duplicate ignores its table choice', 'internal/api/plan.go', 'From: req.Msg.Plan, Table: req.Msg.Table}', 'From: req.Msg.Plan, Table: true}'),
    ('file: any format is read', 'internal/store/planfile.go', 'if f.Format != PlanFileFormat {', 'if false {'),
    ('file: any version is read', 'internal/store/planfile.go', 'if f.Version != PlanFileVersion {', 'if false {'),
    ('file: the weights stay behind', 'internal/store/planfile.go', '`UPDATE plan SET weights = ? WHERE org_id = ? AND id = ?`', '`UPDATE plan SET weights = ? WHERE org_id = ? AND id = -?`'),
    ('file: more people than a plan may have', 'internal/store/planfile.go', 'case len(f.People) > MaxPeoplePerPlan:', 'case len(f.People) > MaxPeoplePerPlan+1:'),
    ('file: two of a kind may share a name', 'internal/store/planfile.go', 'if seen[n] {', 'if false && seen[n] {'),
    ('file: an id that points at nothing passes', 'internal/store/planfile.go', 'if !known[kind][id] {', 'if false {'),
    ('file: a text may be locked', 'internal/store/planfile.go', '\t\t\tif c.Locked {', '\t\t\tif false {'),
    ('file: the locked names stay behind', 'internal/store/planfile.go', 'FROM manual_cell WHERE plan_id = ? ORDER BY id`', 'FROM manual_cell WHERE plan_id = ? AND locked = 0 ORDER BY id`'),
    ('file: a note without an answer stays behind', 'internal/store/planfile.go', "UNION ALL SELECT event_id, person_id, '', note FROM answer_note WHERE plan_id = ?1)", "UNION ALL SELECT event_id, person_id, '', note FROM answer_note WHERE 0)"),
    ("file: a cell's person is not mapped", 'internal/store/planfile.go', 'ref("person", c.Person), label, c.Fills, c.Locked, now)', 'c.Person, label, c.Fills, c.Locked, now)'),
    ('file: restoring deletes the links', 'internal/store/planfile.go', '[]string{"plan_run", "event", "plan_field", "task_combination"', '[]string{"plan_run", "share_link", "event", "plan_field", "task_combination"'),
    ('file: restoring keeps the drafts', 'internal/store/planfile.go', '[]string{"plan_run", "event", "plan_field", "task_combination"', '[]string{"event", "plan_field", "task_combination"'),
    ('file: restoring during a run', 'internal/store/planfile.go', 'if running > 0 {', 'if false {'),
    ('file: a view link restores', 'internal/api/procs.go', 'svc + "PlanService/RestorePlan":     {scope: scopePlan, write: true, link: true,', 'svc + "PlanService/RestorePlan":     {scope: scopePlan, link: true,'),
    ('file: a link makes a plan from a file', 'internal/api/procs.go', 'svc + "PlanService/ImportPlan":      {scope: scopeOrg, write: true, costly: true, file: true}', 'svc + "PlanService/ImportPlan":      {scope: scopeOrg, write: true, link: true, costly: true, file: true}'),
    ('file: a file has the small body cap', 'internal/api/rpc.go', '} else if ok && p.file {', '} else if false {'),
    ('file: an import ignores the name asked for', 'internal/store/planfile.go', 'if strings.TrimSpace(name) == "" {\n\t\tname = f.Name', 'if true {\n\t\tname = f.Name'),
    ("leftovers: an organisation's first plan gets nobody", 'internal/store/store.go', 'return claimLeftovers(ctx, tx, oid, pid)', 'return nil'),
    ("leftovers: another organisation's people are claimed", 'internal/store/copyplan.go', 'SET plan_id = ? WHERE org_id = ? AND plan_id IS NULL`, pid, oid)', 'SET plan_id = ? WHERE ? > 0 AND plan_id IS NULL`, pid, oid)'),
    ('migration 012: the runs keep their old ids', 'internal/planner/remap.go', 'if to, ok := m[n]; ok {\n\t\t\t\treturn tok[:1]', 'if to, ok := m[n]; ok && false {\n\t\t\t\treturn tok[:1]'),
    ('migration 012: an out-of-date run becomes current', 'internal/planner/remap.go', 'current := hashOf(in) == r.Hash', 'current := true || hashOf(in) == r.Hash'),
    ('migration 012: the snapshot keeps the old task ids', 'internal/planner/remap.go', 'snap.Tasks[i].ID = id(tasks, snap.Tasks[i].ID)', 'snap.Tasks[i].ID = snap.Tasks[i].ID'),
    ('access: a link duplicates its plan', 'internal/api/procs.go', '"PlanService/DuplicatePlan":   {scope: scopePlan, write: true},', '"PlanService/DuplicatePlan":   {scope: scopePlan, write: true, link: true},'),
    ("limits: changes are not rate limited", "internal/api/procs.go", "if !ok {\n\t\te := problem(connect.CodeResourceExhausted", "if false {\n\t\te := problem(connect.CodeResourceExhausted"),
    ("limits: making organisations shares the ordinary bucket", "internal/api/procs.go", "if ok && p.costly {", "if false {"),
    ("limits: everyone shares one bucket", "internal/api/procs.go", "strconv.FormatInt(u.ID, 10)", "strconv.FormatInt(u.ID*0, 10)"),
    ("limits: a bucket never fills again", "internal/api/ratelimit.go", "b.tokens = min(l.burst, b.tokens+float64(now.Sub(b.at))/float64(l.every))", "b.tokens = min(l.burst, b.tokens)"),
    ("limits: reading is rate limited", "internal/api/procs.go", "if p.write {\n\t\t\tif err := s.limited(", "if true {\n\t\t\tif err := s.limited("),
    ("limits: without a login changes are limited", "internal/api/procs.go", "\t\tif s.auth == nil { // without a login everyone may do everything, and nothing is limited\n\t\t\tnext.ServeHTTP(w, r)\n\t\t\treturn\n\t\t}\n", ""),
    ("bulk: an event of another plan is taken", "internal/store/bulk.go", "id = ? AND org_id = ? AND plan_id = ?`, id, oid, pid)", "id = ? AND org_id = ? AND ? != 0`, id, oid, pid)"),
    ("bulk: another organisation's person is taken", 'internal/store/bulk.go', '_, err := getPerson(ctx, tx, pid, a.Person); return err', 'return nil'),
    ("bulk: another organisation's task is taken", 'internal/store/bulk.go', 'return inPlan(ctx, tx, "task", pid, p.Task)', 'return nil'),
    ("bulk: a checked id is never checked", "internal/store/bulk.go", "\tif k[id] {", "\tif true {"),
    ("bulk: any number of cells", "internal/store/bulk.go", "if n == 0 || n > MaxCellsPerCall {", "if n == 0 {"),
    ("locks: unlocking removes a name set by hand", "internal/store/locks.go", "AND person_id = ? AND locked = 1`", "AND person_id = ?`"),
    ("locks: another organisation's person is locked", 'internal/store/locks.go', 'return inPlan(ctx, tx, "person", pid, l.Person)', 'return nil'),
    ("locks: another organisation's task is locked", 'internal/store/locks.go', 'return inPlan(ctx, tx, "task", pid, l.Task)', 'return nil'),
    ("locks: an event of another plan is locked", "internal/store/locks.go", "return eventInPlan(ctx, tx, oid, pid, l.Event)", "return nil"),
    ("locks: locking what is locked is a change", "internal/store/locks.go", "changed += int(n)", "changed += int(n) + 1"),
    ("locks: any number of names", "internal/store/locks.go", "if err := cellsCount(len(locks)); err != nil {", "if err := cellsCount(len(locks) + 1); err != nil {"),
    ("draft: setting aside keeps the pin", "internal/store/locks.go", "`UPDATE plan_run SET pinned = 0 WHERE org_id = ? AND plan_id = ?`, oid, pid)", "`SELECT ?, ?`, oid, pid)"),
    ("draft: setting aside reaches every plan", "internal/store/locks.go", "WHERE id = ? AND org_id = ? AND draft_aside = 0`, pid, oid)", "WHERE ? > 0 AND org_id = ? AND draft_aside = 0`, pid, oid)"),
    ("draft: setting aside twice is a change", "internal/store/locks.go", "if n, _ := res.RowsAffected(); n == 0 {\n\t\t\treturn errNothingToChange()", "if n, _ := res.RowsAffected(); n < 0 {\n\t\t\treturn errNothingToChange()"),
    ("draft: a new run leaves the drafts aside", "internal/store/runs.go", "`UPDATE plan SET draft_aside = 0 WHERE id = ? AND org_id = ?`, pid, oid)", "`UPDATE plan SET draft_aside = draft_aside WHERE id = ? AND org_id = ?`, pid, oid)"),
    ("draft: a pin leaves the drafts aside", "internal/store/runs.go", "`UPDATE plan SET draft_aside = 0 WHERE org_id = ? AND id = ?`, oid, pid)", "`UPDATE plan SET draft_aside = draft_aside WHERE org_id = ? AND id = ?`, oid, pid)"),
    ("draft: clearing does nothing", "internal/store/locks.go", "`UPDATE plan SET draft_aside = 0 WHERE id = ? AND org_id = ? AND draft_aside = 1`, pid, oid)", "`UPDATE plan SET draft_aside = 1 WHERE id = ? AND org_id = ? AND draft_aside = 1`, pid, oid)"),
    ("draft: clearing reaches every plan", "internal/store/locks.go", "SET draft_aside = 0 WHERE id = ? AND org_id = ? AND draft_aside = 1`, pid, oid)", "SET draft_aside = 0 WHERE ? > 0 AND org_id = ? AND draft_aside = 1`, pid, oid)"),
    ("draft: clearing when nothing is aside is a change", "internal/store/locks.go", "AND draft_aside = 1`, pid, oid)\n\t\tif err != nil {\n\t\t\treturn err\n\t\t}\n\t\tif n, _ := res.RowsAffected(); n == 0 {", "AND draft_aside = 1`, pid, oid)\n\t\tif err != nil {\n\t\t\treturn err\n\t\t}\n\t\tif n, _ := res.RowsAffected(); n < 0 {"),
    ("draft: GET plan never says aside", "internal/store/store.go", "&p.CreatedAt, &p.DraftAside)", "&p.CreatedAt, new(bool))"),
    ("draft: a name set by hand counts as kept", "internal/planner/input.go", "\t\t\tif c.Locked {\n\t\t\t\tsnap.Kept", "\t\t\tif true {\n\t\t\t\tsnap.Kept"),
    ("draft: no name is kept", "internal/planner/view.go", "Kept: a.Locked && kept[a.Date+\"/\"+a.Task+\"/\"+a.Person]", "Kept: false"),
    ("bulk: places above the most", "internal/store/bulk.go", "if p.Slots < 0 || p.Slots > maxSlots {", "if p.Slots < 0 {"),
    ("bulk: any answer level", "internal/store/bulk.go", "if a.Level != \"\" && !eventLevels[a.Level] {", "if a.Level == \"-\" {"),
    ("bulk: an empty answer is kept", "internal/store/bulk.go", "res, err = tx.ExecContext(ctx, `DELETE FROM person_event WHERE", "res, err = tx.ExecContext(ctx, `SELECT 1 FROM person_event WHERE"),
    ("bulk: unchanged places are written", "internal/store/bulk.go", "\t\t\tif before == p.Slots {\n\t\t\t\tcontinue\n\t\t\t}\n", ""),
    ("notes: another organisation's person", 'internal/store/notes.go', 'if _, err := getPerson(ctx, tx, pid, personID); err != nil {', 'if _, err := getPerson(ctx, tx, pid, personID); err != nil && false {'),
    ("notes: an event of another plan", "internal/store/notes.go", "if err := eventInPlan(ctx, tx, oid, pid, eventID); err != nil {", "if err := eventInPlan(ctx, tx, oid, pid, eventID); err != nil && false {"),
    ("notes: no length cap", "internal/store/notes.go", "if utf8.RuneCountInString(note) > MaxNoteRunes ||", "if utf8.RuneCountInString(note) > MaxNoteRunes*2 ||"),
    ("notes: an empty note is stored", "internal/store/notes.go", "\tif note == \"\" {", "\tif false {"),
    ("notes: not trimmed", "internal/store/notes.go", "\tnote = strings.TrimSpace(note)\n", ""),
    ("notes: the same note again is a change", "internal/store/notes.go", "if before == note {", "if false {"),
    ("notes: listed across plans", "internal/store/table.go", "FROM answer_note WHERE org_id = ? AND plan_id = ?", "FROM answer_note WHERE org_id = ? AND ? != 0"),
    ("guide: /llms.txt is not served", "internal/api/api.go", "\"logo.svg\", \"llms.txt\"}", "\"logo.svg\"}"),
    ("guide: /llms.txt is served as a page", "internal/api/api.go", "\tcase strings.HasSuffix(name, \".txt\"):\n", "\tcase name == \"-\":\n"),
    ("film: the video is served as a page", "internal/api/api.go", "\tcase strings.HasSuffix(name, \".mp4\"):\n", "\tcase name == \"-\":\n"),
    ("film: assets have no ETag, so a check downloads it all again", "internal/api/api.go", 'w.Header().Set("ETag", `"`+v+`"`)', "_ = v"),
    ("film: sent whole, never in ranges", "internal/api/api.go", "http.ServeContent(w, r, name, time.Time{}, bytes.NewReader(b))", "_, _ = time.Time{}, bytes.NewReader(b)\n\tw.Write(b)"),
    ("invite: an invitation for one person is never used up", "internal/store/links.go", "n == 1 && once {", "n == 1 && once && false {"),
    ("invite: a member opening an invitation for one person uses it up", "internal/store/links.go", "n == 1 && once {", "n >= 0 && once {"),
    ("invite: a view or edit link may be for one person", "internal/store/links.go", "if singleUse && level != LevelJoin {", "if false {"),
    ("people: a new person ignores the section", "internal/store/store.go", "\t\t\tsec = section\n", "\t\t\t_ = section\n"),
    ("people: another organisation's section is taken", 'internal/store/store.go', 'SELECT 1 FROM person_section WHERE id = ? AND plan_id = ?`, section, pid)', 'SELECT 1 FROM person_section WHERE id = ? AND ? > 0`, section, pid)'),
    ("index: every page may be indexed", "internal/api/api.go", "return s.auth != nil && r.URL.Path == \"/\"", "return s.auth != nil"),
    ("index: without a login the start page may be indexed", "internal/api/api.go", "return s.auth != nil && r.URL.Path == \"/\"", "return r.URL.Path == \"/\""),
    ("access: the maker of an organisation is not its admin", "internal/store/access.go", "id, userID, RoleAdmin, o.CreatedAt)", "id, userID, RoleMember, o.CreatedAt)"),
    ("access: a taken address is refused, telling it exists", "internal/store/access.go", "if isUnique(err) && n < 1000 {", "if false {"),
    ("access: an expired session works", "internal/store/access.go", "WHERE s.token_hash = ? AND s.expires_at > ?`, tokenHash, s.stamp())", "WHERE s.token_hash = ? AND ? != ''`, tokenHash, s.stamp())"),
    ("access: signing out keeps the session", "internal/store/access.go", "`DELETE FROM session WHERE token_hash = ? RETURNING id_token`", "`SELECT id_token FROM session WHERE token_hash = ?`"),
    ("access: the sign-in's state is not checked", "internal/api/auth.go", "case q.Get(\"state\") != st.State:", "case false:"),
    ("access: the ID token's nonce is not checked", "internal/api/auth.go", "if idt.Nonce != st.Nonce {", "if false {"),
    ("access: after signing in, any address is followed", "internal/api/auth.go", "if !strings.HasPrefix(next, \"/\") || strings.HasPrefix(next, \"//\")", "if !strings.HasPrefix(next, \"/\")"),
    ("access: the session cookie is not __Host-", "internal/api/auth.go", "return \"__Host-\" + name", "return name"),
    ("access: an organisation's members are kept when it is deleted", "internal/store/manage.go", "\"membership\", \"share_link\"}", "\"share_link\"}"),
    # the page's assets are versioned, so no cache can pair a new page with an old script (2026-11-20)
    ("the page links its assets without a version", "internal/api/api.go", 'page = strings.ReplaceAll(page, `"/`+a+`"`, `"/`+a+`?v=`+s.version[a]+`"`)', "page, _ = strings.Clone(page), a"),
    ("an asset with an old version may be cached", "internal/api/api.go", 'if v := r.URL.Query().Get("v"); v != "" && v == s.version[name] {', 'if v := r.URL.Query().Get("v"); v != "" {'),
    ("an asset without a version may be cached", "internal/api/api.go", 'if v := r.URL.Query().Get("v"); v != "" && v == s.version[name] {', 'if v := r.URL.Query().Get("v"); v == s.version[name] {'),
    ('tenant: a person is updated without the org guard', 'internal/store/store.go', 'FROM person WHERE id = ? AND plan_id = ?`, id, pid)', 'FROM person WHERE id = ? AND ? > 0`, id, pid)'),
    ("tenant: a plan is fetched without the org", "internal/store/store.go", "WHERE o.slug = ? AND p.slug = ?", "WHERE ? != '' AND p.slug = ?"),
    ('tenant: people are listed without the org', 'internal/store/store.go', 'WHERE p.plan_id = ? ORDER BY x.position', 'WHERE ? > 0 ORDER BY x.position'),
    ("tenant: plans are listed without the org", "internal/store/store.go", "FROM plan WHERE org_id = ? ORDER BY id DESC", "FROM plan WHERE ? > 0 ORDER BY id DESC"),
    ("foreign keys off", "internal/store/store.go", 'q.Add("_pragma", "foreign_keys(1)")', 'q.Add("_pragma", "foreign_keys(0)")'),
    ("cross-site writes are allowed", "internal/api/api.go", "http.NewCrossOriginProtection().Handler(recoverer(s.who(mux), log))", "recoverer(s.who(mux), log)"),
    ("a database with unknown migrations is opened", "internal/store/store.go", "if !known[v] {", "if false {"),
    ("an organisation can be duplicated", "internal/store/migrations/001_schema.sql", "slug       TEXT NOT NULL UNIQUE,", "slug       TEXT NOT NULL,"),
    ("a plan can be duplicated in the organisation", "internal/store/migrations/001_schema.sql", "UNIQUE (org_id, slug)", "UNIQUE (id)"),
    ('a person can be duplicated in the plan', 'internal/store/migrations/012_everything_per_plan.sql', '    UNIQUE (plan_id, name),\n    FOREIGN KEY (org_id, plan_id) REFERENCES plan (org_id, id),\n    FOREIGN KEY (org_id, section_id) REFERENCES person_section', '    UNIQUE (id),\n    FOREIGN KEY (org_id, plan_id) REFERENCES plan (org_id, id),\n    FOREIGN KEY (org_id, section_id) REFERENCES person_section'),
    ("a change without a new value is accepted", "internal/store/store.go", "if len(changes) == 0 {", "if false {"),
    # setup and dates (phase 2)
    ('tenant: a reference is checked without the org', 'internal/store/setup.go', 'WHERE id = ? AND plan_id = ?`, id, pid).Scan(&one)', 'WHERE id = ? AND ? > 0`, id, pid).Scan(&one)'),
    ("tenant: a plan is looked up without the org", "internal/store/setup.go", "SELECT id FROM plan WHERE org_id = ? AND slug = ?", "SELECT id FROM plan WHERE ? > 0 AND slug = ?"),
    ('tenant: a task is updated without the org guard', 'internal/store/setup.go', 'SELECT id, name, planned, COALESCE(section_id, 0) FROM task WHERE id = ? AND plan_id = ?', 'SELECT id, name, planned, COALESCE(section_id, 0) FROM task WHERE id = ? AND ? > 0'),
    ('tenant: tasks are listed without the org', 'internal/store/setup.go', 'WHERE t.plan_id = ? ORDER BY COALESCE(x.position, -1), t.position, t.id`, pid)', 'WHERE ? > 0 ORDER BY COALESCE(x.position, -1), t.position, t.id`, pid)'),
    ('tenant: combinations are listed without the org', 'internal/store/setup.go', 'FROM task_combination WHERE plan_id = ? ORDER BY', 'FROM task_combination WHERE ? > 0 ORDER BY'),
    ("tenant: events are listed without the plan", "internal/store/events.go", "WHERE d.org_id = ? AND d.plan_id = ? ORDER BY ", "WHERE d.org_id = ? AND ? > 0 ORDER BY "),
    ("tenant: an event is fetched without the plan", "internal/store/events.go", "WHERE d.id = ? AND d.org_id = ? AND d.plan_id = ?", "WHERE d.id = ? AND d.org_id = ? AND ? > 0"),
    ("a combination is not stored with the smallest id first", "internal/store/setup.go", "if a > b {", "if false {"),
    ("a combination with itself", "internal/store/setup.go", "if a == b {", "if false {"),
    ("«standard» does not remove the setting", "internal/store/setup.go", 'if level == "standard" {', "if false {"),
    ('a task in use can be deleted', 'internal/store/setup.go', 'DELETE FROM task WHERE id = ? AND plan_id = ?`, id, pid); isForeignKey(err) {', 'DELETE FROM task WHERE id = ? AND plan_id = ?`, id, pid); false {'),
    ("an invalid date in an event is accepted", "internal/store/events.go", "day, ok := parseISODate(d)\n\t\tif !ok {", "day, ok := parseISODate(d)\n\t\tif false && !ok {"),
    ("two events on the same day are refused", "internal/store/migrations/001_schema.sql", "CREATE INDEX event_plan ON event (plan_id, date, id);", "CREATE UNIQUE INDEX event_plan ON event (plan_id, date);"),
    ("every week until: a date that comes twice gives two events", "internal/store/events.go", "if k := x.Format(\"2006-01-02\"); !seen[k] {", "if k := x.Format(\"2006-01-02\"); true {"),
    ("every week until: no limit on the range", "internal/store/events.go", "if last.Sub(day) > maxRepeatDays*24*time.Hour {", "if false {"),
    # planning (phase 4)
    ("tenant: a run is fetched without org and plan", "internal/store/runs.go", "FROM plan_run WHERE id = ? AND org_id = ? AND plan_id = ?`, id, oid, pid)", "FROM plan_run WHERE id = ? AND ? > 0 AND ? > 0`, id, oid, pid)"),
    ("tenant: a run is fetched without the plan", "internal/store/runs.go", "FROM plan_run WHERE id = ? AND org_id = ? AND plan_id = ?`, id, oid, pid)", "FROM plan_run WHERE id = ? AND org_id = ? AND ? > 0`, id, oid, pid)"),
    ("tenant: runs are listed without org and plan", "internal/store/runs.go", "FROM plan_run WHERE org_id = ? AND plan_id = ? AND (pinned = 1 OR", "FROM plan_run WHERE ? > 0 AND ? > 0 AND (pinned = 1 OR"),
    ("tenant: runs are listed without the plan", "internal/store/runs.go", "FROM plan_run WHERE org_id = ? AND plan_id = ? AND (pinned = 1 OR", "FROM plan_run WHERE org_id = ? AND ? > 0 AND (pinned = 1 OR"),
    # rename and delete an organisation or a plan
    ("delete plan: the plan's runs are kept", 'internal/store/manage.go', '[]string{"plan_run", "event", "plan_field", "share_link", "task_combination", "person_task", "person", "person_section", "task", "task_section"}', '[]string{"event", "plan_field", "share_link", "task_combination", "person_task", "person", "person_section", "task", "task_section"}'),
    ("delete plan: the plan's events are kept", 'internal/store/manage.go', '[]string{"plan_run", "event", "plan_field", "share_link", "task_combination", "person_task", "person", "person_section", "task", "task_section"}', '[]string{"plan_run", "plan_field", "share_link", "task_combination", "person_task", "person", "person_section", "task", "task_section"}'),
    ("delete plan: manual cells do not follow their event", "internal/store/migrations/001_schema.sql", "ON DELETE CASCADE, -- cells follow their event", ", -- cells follow their event"),
    ("delete plan: answers do not follow their event", "internal/store/migrations/001_schema.sql", "ON DELETE CASCADE -- answers follow their event", "-- answers follow their event"),
    ("delete plan: a run in progress does not block", "internal/store/manage.go", "if running > 0 {", "if false {"),
    ("delete organisation: plans do not block", "internal/store/manage.go", "if plans > 0 {", "if false {"),
    ("delete organisation: the confirmation is not checked", "internal/store/manage.go", "if confirm != o.Slug {", "if false {"),
    ("rename organisation: the same name is accepted", "internal/store/manage.go", "SELECT id, name FROM organization WHERE slug = ?`, orgSlug).Scan(&id, &old)", "SELECT id, name || '~' FROM organization WHERE slug = ?`, orgSlug).Scan(&id, &old)"),
    # a time of day on an event
    ("event time: any text is accepted as a time", "internal/store/events.go", '_, err := time.Parse("15:04", t)', '_, _ = time.Parse("15:04", t); var err error'),
    ("event time: a one-digit hour is accepted", "internal/store/events.go", "if len(t) != 5 || t[2] != ':' {", "if false {"),
    ("event time: an end time without a start time is accepted", "internal/store/events.go", 'if en != "" && st == "" {', "if false {"),
    ("event time: an end time before the start is accepted", "internal/store/events.go", 'if en != "" && en <= st {', "if false {"),
    ("event time: an end time equal to the start is accepted", "internal/store/events.go", "en <= st {", "en < st {"),
    ("events: the time of day is ignored in the order", "internal/store/events.go", "eventOrder = `d.date, CASE WHEN d.start_time = '' THEN 1 ELSE 0 END, d.start_time, d.id`", "eventOrder = `d.date, d.id`"),
    ("events: those without a time come first", "internal/store/events.go", "CASE WHEN d.start_time = '' THEN 1 ELSE 0 END", "CASE WHEN d.start_time = '' THEN 0 ELSE 1 END"),
    ("events: the planner's input follows the time of day", "internal/store/planning_data.go", "ORDER BY d.date, d.id`, []any{oid, pid},", "ORDER BY `+eventOrder, []any{oid, pid},"),
    ('added events: the times are not stored', 'internal/store/events.go', 'Event{Date: d, StartTime: start, EndTime: end}', 'Event{Date: d, StartTime: start[:0], EndTime: end[:0]}'),
    ("event update: a changed time is not saved", "internal/store/events.go", "start, end = ns, ne", "_, _ = ns, ne"),
    ("view: an event shows the time it had when the run was made", "internal/planner/view.go", "row.StartTime, row.EndTime = cur.StartTime, cur.EndTime", "_, _ = cur.StartTime, cur.EndTime"),
    # migration 006: an event's description became a details row
    ("description row: the descriptions are lost", "internal/store/migrations/006_description_as_field.sql", "WHERE trim(replace(replace(replace(e.description, char(13), ''), char(10), ' '), char(9), ' ')) != '';", "WHERE 0;"),
    ("description row: the other rows are not moved down", "internal/store/migrations/006_description_as_field.sql", "SET position = position + 1", "SET position = position"),
    ("description row: a row already named Description is ignored", "internal/store/migrations/006_description_as_field.sql", "THEN 'Event description' ELSE", "THEN 'Description' ELSE"),
    ("view: events of a date are not in time order", "internal/planner/view.go", "return a.StartTime < b.StartTime", "return false"),
    ("view: events without a time come first", "internal/planner/view.go", "return a.StartTime != \"\"", "return a.StartTime == \"\""),
    ("event time: a malformed time can be stored", "internal/store/migrations/001_schema.sql", "CHECK (start_time = '' OR start_time GLOB '[0-2][0-9]:[0-5][0-9]')", ""),
    ("event time: an end time without a start can be stored", "internal/store/migrations/001_schema.sql", "AND start_time <> '' AND end_time > start_time", ""),
    # pin a run as the plan's current plan
    ("pin: a pinned run is pruned", "internal/store/runs.go", "WHERE plan_id = ? AND pinned = 0 AND id NOT IN", "WHERE plan_id = ? AND id NOT IN"),
    ("pin: a pinned run drops out of the list", "internal/store/runs.go", "AND (pinned = 1 OR id IN (SELECT", "AND (0 = 1 OR id IN (SELECT"),
    ("pin: a run that is not finished can be pinned", "internal/store/runs.go", 'if status != "done" {', "if false {"),
    ("pin: pinning another run does not move the pin", "internal/store/runs.go", "UPDATE plan_run SET pinned = 0 WHERE org_id = ? AND plan_id = ?", "UPDATE plan_run SET pinned = 0 WHERE org_id = ? AND plan_id = ? AND 0 = 1"),
    ("pin: pinning twice is not refused", "internal/store/runs.go", "if (pinned == 1) == pin {", "if false {"),
    ("tenant: pin finds the run without org and plan", "internal/store/runs.go", "WHERE id = ? AND org_id = ? AND plan_id = ?`, runID, oid, pid).Scan(&status, &pinned)", "WHERE id = ? AND ? > 0 AND ? > 0`, runID, oid, pid).Scan(&status, &pinned)"),
    ("tenant: pin finds the run without plan", "internal/store/runs.go", "WHERE id = ? AND org_id = ? AND plan_id = ?`, runID, oid, pid).Scan(&status, &pinned)", "WHERE id = ? AND org_id = ? AND ? > 0`, runID, oid, pid).Scan(&status, &pinned)"),
    ("pin: a plan can have several pinned runs", "internal/store/migrations/001_schema.sql", "CREATE UNIQUE INDEX plan_run_pinned", "CREATE INDEX plan_run_pinned"),
    ("the seed is not counted up", "internal/store/runs.go", "return int(last.Int64) + 1, nil", "return int(last.Int64), nil"),
    ("old runs are not pruned", "internal/store/runs.go", "DELETE FROM plan_run WHERE plan_id = ? AND pinned = 0 AND id NOT IN", "DELETE FROM plan_run WHERE plan_id = ? AND pinned = 0 AND 0 = 1 AND id NOT IN"),
    ("a finished run can be finished again", "internal/store/runs.go", 'if status != "running" {', "if false {"),
    ("only one run at a time", "internal/planner/service.go", "if s.running {", "if false {"),
    ("time limit without a lower limit", "internal/planner/service.go", "if p.TimeLimit < MinTimeLimit || p.TimeLimit > MaxTimeLimit {", "if p.TimeLimit > MaxTimeLimit {"),
    ("time limit without an upper limit", "internal/planner/service.go", "if p.TimeLimit < MinTimeLimit || p.TimeLimit > MaxTimeLimit {", "if p.TimeLimit < MinTimeLimit {"),
    ("«cannot be proposed» is not sent to the planner", "internal/planner/input.go", "}{pid(person.ID), person.Proposable})", "}{pid(person.ID), true})"),
    ("an out-of-date plan is not detected", "internal/planner/view.go", "v.Run.Stale = hash != r.InputHash", "v.Run.Stale = hash == \"\""),
    ("the check is not read from the answer", "internal/planner/view.go", 'v.Run.Violations = out.Violations', 'v.Run.Violations = []string{}'),
    ("API: planning without a planner does not give 503", "internal/api/rpc.go", "case errors.Is(err, planner.ErrUnavailable):", "case false:"),
    ("API: busy does not give 409", "internal/api/rpc.go", "case errors.Is(err, planner.ErrBusy):", "case false:"),
    ("places for tasks that are not distributed", "internal/planner/input.go", "if planned[task] {\n\t\t\t\tsnap.Places", "if true {\n\t\t\t\tsnap.Places"),
    ("a locked person is not shown as locked", "internal/planner/view.go", "Weak: weak, Locked: a.Locked,", "Weak: weak, Locked: false,"),
    ("a manual text is not shown", "internal/planner/view.go", "c.texts = append(c.texts, CellText{Text: m.Label, Fills: fills})", "c.texts = c.texts[:0]"),
    ("places do not count texts", "internal/planner/view.go", "c.Slots += x.Fills", "c.Slots += x.Fills * 0"),
    ("a place without an answer from the planner is dropped", "internal/planner/view.go", "if n > 0 && cells[key{eid(e.ID), tid(task)}] == nil {", "if false {"),
    ("a warning about «cannot be proposed» is shown", "internal/planner/explain.go", 'case "not_proposable":\n\t\t\treturn ""', 'case "not_proposable":\n\t\t\treturn "x"'),
    ("the selection is not named in the explanation", "internal/planner/explain.go", 's = n.t("explain.selection", strings.Join(names, ", "))', 's = n.t("explain.selection_empty")'),
    # manual cells and selections (round 2)
    ("tenant: cells are listed without org and plan", "internal/store/cells.go", "WHERE c.org_id = ? AND c.plan_id = ? ORDER BY", "WHERE ? > 0 AND ? > 0 ORDER BY"),
    ("tenant: cells are listed without the plan", "internal/store/cells.go", "WHERE c.org_id = ? AND c.plan_id = ? ORDER BY", "WHERE c.org_id = ? AND ? > 0 ORDER BY"),
    ("tenant: a cell is deleted without the plan", "internal/store/cells.go", "WHERE c.id = ? AND c.org_id = ? AND c.plan_id = ?`, id, oid, pid)", "WHERE c.id = ? AND c.org_id = ? AND ? > 0`, id, oid, pid)"),
    ("tenant: selections are listed without the plan", "internal/store/cells.go", "WHERE m.org_id = ? AND m.plan_id = ? ORDER BY", "WHERE m.org_id = ? AND ? > 0 ORDER BY"),
    ("tenant: a cell's task is looked up without the org", 'internal/store/cells.go', 'SELECT name FROM task WHERE id = ? AND plan_id = ?`, in.TaskID, pid)', 'SELECT name FROM task WHERE id = ? AND ? > 0`, in.TaskID, pid)'),
    ("tenant: a cell's person is looked up without the org", 'internal/store/cells.go', 'SELECT name FROM person WHERE id = ? AND plan_id = ?`, in.PersonID, pid)', 'SELECT name FROM person WHERE id = ? AND ? > 0`, in.PersonID, pid)'),
    ("tenant: a selection's person is looked up without the org", 'internal/store/cells.go', 'SELECT name FROM person WHERE id = ? AND plan_id = ?`, p, pid)', 'SELECT name FROM person WHERE id = ? AND ? > 0`, p, pid)'),
    ("one click: a person's task can be neutral again", "internal/store/preferences.go", 'taskLevels  = map[string]bool{"poor": true, "good": true}', 'taskLevels  = map[string]bool{"poor": true, "neutral": true, "good": true}'),
    ("one click: a pair can be stored as impractical", "internal/store/setup.go", 'var combinationLevels = map[string]bool{"cannot": true, "practical": true}', 'var combinationLevels = map[string]bool{"cannot": true, "impractical": true, "practical": true}'),
    ('a cell without an event of the plan is accepted', 'internal/store/cells.go', 'if _, err := getEvent(ctx, tx, oid, pid, in.EventID); err != nil {', 'if _, err := getEvent(ctx, tx, oid, pid, in.EventID); false && err != nil {'),
    ('a selection without an event of the plan is accepted', 'internal/store/cells.go', 'if _, err := getEvent(ctx, tx, oid, pid, eventID); err != nil {', 'if _, err := getEvent(ctx, tx, oid, pid, eventID); false && err != nil {'),
    ("a cell naming two things or none is accepted", "internal/store/cells.go", "if kinds != 1 {", "if kinds > 5 {"),
    ("a person fills several places in a cell", "internal/store/cells.go", " || (in.PersonID != 0 && fills != 1)", ""),
    ("a selection for a task that is not distributed", "internal/store/cells.go", "if !planned {", "if false {"),
    ('the same cell twice gives no conflict', 'internal/store/cells.go', 'if isUnique(err) {\n\t\t\treturn Conflict("cell_exists"', 'if false {\n\t\t\treturn Conflict("cell_exists"'),
    ('the selection is not replaced', 'internal/store/cells.go', 'AND event_id = ? AND task_id = ?`, oid, pid, eventID, taskID)', 'AND event_id = ? AND task_id = ? AND 0`, oid, pid, eventID, taskID)'),
    ("a selection for one task removes others' selections", 'internal/store/cells.go', 'AND event_id = ? AND task_id = ?`, oid, pid, eventID, taskID)', 'AND event_id = ? AND ? > 0`, oid, pid, eventID, taskID)'),
    ("the same person twice in the same cell", "internal/store/migrations/001_schema.sql", "CREATE UNIQUE INDEX manual_cell_person", "CREATE INDEX manual_cell_person"),
    ("a cell naming several things (CHECK)", "internal/store/migrations/001_schema.sql", "CHECK ((person_id IS NOT NULL) + (label IS NOT NULL) = 1),", "CHECK (1),"),
    ("a selection does not follow its event on deletion", "internal/store/migrations/001_schema.sql", "ON DELETE CASCADE, -- selections follow their event", ", -- selections follow their event"),
    ("places for a text cell are not sent", "internal/planner/input.go", "l.Label, l.Fills = c.Label, c.Fills", "l.Label = c.Label"),
    ("a selection with null instead of an empty list", "internal/planner/input.go", "People: []string{}}", "People: nil}"),
    ("an empty selection is not explained", "internal/planner/explain.go", 'if _, has := why["outside_selection"]; has || why["selection"] != nil {', 'if why["selection"] != nil {'),
    # weighting per plan
    ("an unknown weight is accepted", "internal/store/weights.go", "if !ok {\n\t\t\treturn nil, Invalid(\"weight_unknown\"", "if !ok && false {\n\t\t\treturn nil, Invalid(\"weight_unknown\""),
    ("a weight over the limit is accepted", "internal/store/weights.go", "v < spec.Min || v > spec.Max", "v < spec.Min"),
    ("a weight under the limit is accepted", "internal/store/weights.go", "v < spec.Min || v > spec.Max", "v > spec.Max"),
    ("a number equal to the default is stored", "internal/store/weights.go", "if v != spec.Default {", "if true {"),
    ("a weighting without change is accepted", "internal/store/weights.go", "if len(changes) == 0 {", "if false {"),
    ("tenant: weights are fetched without the plan", "internal/store/weights.go", "SELECT weights FROM plan WHERE org_id = ? AND id = ?`, oid, pid)", "SELECT weights FROM plan WHERE org_id = ? AND ? > 0`, oid, pid)"),
    ("tenant: weights are written without the plan", "internal/store/weights.go", "UPDATE plan SET weights = ? WHERE org_id = ? AND id = ?`, string(b), oid, pid)", "UPDATE plan SET weights = ? WHERE org_id = ? AND ? > 0`, string(b), oid, pid)"),
    ("weights are not sent to the planner", "internal/planner/input.go", "in.Params = weightParams(d.Weights) // the weights", "in.Params = nil // the weights"),
    ("weights with a dot are not nested", "internal/planner/input.go", 'if group, name, nested := strings.Cut(key, "."); nested {', 'if group, name, nested := strings.Cut(key, "."); nested && false {'),
    ("empty lists are sent as null", "internal/planner/input.go", "if v := reflect.ValueOf(p).Elem(); v.IsNil() {", "if v := reflect.ValueOf(p).Elem(); false {"),
    # server texts in two languages
    ("i18n: nn is not Norwegian", "internal/i18n/i18n.go", 'case "nb", "no", "nn":', 'case "nb", "no":'),
    ("i18n: a missing key falls back to Norwegian", "internal/i18n/i18n.go", "if f, ok = en[key]; !ok {", "if f, ok = nb[key]; !ok {"),
    ("API: the language of a run view is ignored", "internal/api/draft.go", "i18n.Parse(m.Lang)", "i18n.EN"),
    ("API: the code and parameters of an error are dropped", "internal/api/rpc.go", "code, params = c.Code, c.Params", "_ = c"),
    ("view: compromises are always English", "internal/planner/view.go", 'v.Weak = append(v.Weak, i18n.T(l, "compromise",', 'v.Weak = append(v.Weak, i18n.T(i18n.EN, "compromise",'),
    ("view: explanations are always English", "internal/planner/view.go", "Event: eventName, L: l}", "Event: eventName, L: i18n.EN}"),
    # migration 9: English codes
    # the person's answers (phase 3)
    ('tenant: a person is fetched without the org', 'internal/store/preferences.go', 'FROM person WHERE id = ? AND plan_id = ?`, id, pid).', 'FROM person WHERE id = ? AND ? > 0`, id, pid).'),
    ('tenant: a task is fetched without the org on choice', 'internal/store/preferences.go', 'WHERE id = ? AND plan_id = ? AND planned = 1`, taskID, pid)', 'WHERE id = ? AND ? > 0 AND planned = 1`, taskID, pid)'),
    ("tenant: the event does not belong to the plan", "internal/store/preferences.go", "SELECT 1 FROM event WHERE id = ? AND org_id = ? AND plan_id = ?", "SELECT 1 FROM event WHERE id = ? AND org_id = ? AND ? > 0"),
    ('pref: a task that is not distributed can be chosen', 'internal/store/preferences.go', 'WHERE id = ? AND plan_id = ? AND planned = 1`, taskID, pid)', 'WHERE id = ? AND plan_id = ?`, taskID, pid)'),
    ("pref: task level without a check", "internal/store/preferences.go", "if !taskLevels[level] {", "if false {"),
    ("pref: event level without a check", "internal/store/preferences.go", 'if l != "" && !eventLevels[l] {', 'if l == "aldri" {'),
    ("pref: neutral does not remove the answer", "internal/store/preferences.go", 'if want == "" {', "if false {"),
    ("pref: an unchanged answer is accepted", "internal/store/preferences.go", "if changed == 0 {", "if false {"),
    ("pref: an unchanged task choice is accepted", "internal/store/preferences.go", "if before == level {", "if false {"),
    ("API takes any content type, not only JSON or binary", "internal/api/rpc.go", "len(ct) < 16 || ct[:16] != \"application/json\"", "len(ct) < 0"),
    ("API accepts unknown fields", "internal/api/rpc.go", "protojson.UnmarshalOptions{DiscardUnknown: false}", "protojson.UnmarshalOptions{DiscardUnknown: true}"),
    ("API has no size limit", "internal/api/rpc.go", "io.ReadAll(http.MaxBytesReader(w, r.Body, max))", "io.ReadAll(http.MaxBytesReader(w, r.Body, max<<20))"),
    ("API lacks security headers", "internal/api/api.go", 'h.Set("Content-Security-Policy"', 'h.Set("X-Csp-Av"'),
    # the table: places per event, info rows, everyone's answers, one task against all the others
    ("tenant: places per event are listed without the plan", "internal/store/table.go", "FROM event_task WHERE org_id = ? AND plan_id = ? ORDER BY", "FROM event_task WHERE org_id = ? AND ? > 0 ORDER BY"),
    ('tenant: a task gets places without the org', 'internal/store/table.go', 'if err := inPlan(ctx, tx, "task", pid, taskID); err != nil {', 'if err := error(nil); err != nil {'),
    ("tenant: details rows are listed without the plan", "internal/store/table.go", "SELECT id, name, position, frozen FROM plan_field WHERE org_id = ? AND plan_id = ? ORDER BY", "SELECT id, name, position, frozen FROM plan_field WHERE org_id = ? AND ? > 0 ORDER BY"),
    ("tenant: info values are listed without the plan", "internal/store/table.go", "FROM event_field WHERE org_id = ? AND plan_id = ? ORDER BY", "FROM event_field WHERE org_id = ? AND ? > 0 ORDER BY"),
    ("tenant: a details row is fetched without the plan", "internal/store/table.go", "SELECT id, name, position, frozen FROM plan_field WHERE id = ? AND org_id = ? AND plan_id = ?", "SELECT id, name, position, frozen FROM plan_field WHERE id = ? AND org_id = ? AND ? > 0"),
    ("tenant: the table's answers are listed without the plan", "internal/store/table.go", "FROM person_event WHERE org_id = ? AND plan_id = ? ORDER BY", "FROM person_event WHERE org_id = ? AND ? > 0 ORDER BY"),
    ("tenant: the table's task choices are listed without the plan", 'internal/store/table.go', 'FROM person_task WHERE org_id = ? AND plan_id = ? ORDER BY', 'FROM person_task WHERE org_id = ? AND ? > 0 ORDER BY'),
    ('tenant: one task against all is looked up without the org', 'internal/store/table.go', 'SELECT name FROM task WHERE id = ? AND plan_id = ?`, taskID, pid).Scan(&name)', 'SELECT name FROM task WHERE id = ? AND ? > 0`, taskID, pid).Scan(&name)'),
    ("tenant: one task against all reaches other organisations' tasks", 'internal/store/table.go', 'SELECT id FROM task WHERE plan_id = ? AND id <> ? ORDER BY id', 'SELECT id FROM task WHERE ? > 0 AND id <> ? ORDER BY id'),
    ("places: any number is accepted", "internal/store/table.go", "if slots < 0 || slots > maxSlots {", "if false {"),
    ("places: the same places again are accepted", "internal/store/table.go", "if before == slots {", "if false {"),
    ("places: a deleted event keeps its places", "internal/store/migrations/001_schema.sql", "ON DELETE CASCADE, -- places follow their event", ", -- places follow their event"),
    ("places: a task with places on an event cannot be deleted", "internal/store/migrations/001_schema.sql", "ON DELETE CASCADE -- and their task", "-- and their task"),
    ("places: the API resets when the number is missing", "internal/api/plan.go", "n, err := required(m.Slots, \"places_invalid\", \"send the number of places in slots\", map[string]any{\"max\": 50})", "n, err := m.GetSlots(), error(nil)"),
    ("fields: a plan has any number of details rows", "internal/store/table.go", "if n >= maxFieldsPerPlan {", "if false {"),
    ("fields: an info value of any length", "internal/store/table.go", "utf8.RuneCountInString(value) > maxFieldValueRune ||", "utf8.RuneCountInString(value) > 1<<20 ||"),
    ("fields: an empty value is stored", "internal/store/table.go", 'if value == "" {', "if false {"),
    ("fields: the same value again is accepted", "internal/store/table.go", "if before == value {", "if false {"),
    ("fields: a deleted row keeps its values", "internal/store/migrations/001_schema.sql", "REFERENCES plan_field (org_id, plan_id, id) ON DELETE CASCADE", "REFERENCES plan_field (org_id, plan_id, id)"),
    ('fields: a deleted plan keeps its details rows', 'internal/store/manage.go', '[]string{"plan_run", "event", "plan_field", "share_link", "task_combination", "person_task", "person", "person_section", "task", "task_section"}', '[]string{"plan_run", "event", "share_link", "task_combination", "person_task", "person", "person_section", "task", "task_section"}'),
    ("copy: the names that were locked are copied too", "internal/store/events.go", "WHERE event_id = ? AND org_id = ? AND plan_id = ? AND locked = 0`", "WHERE event_id = ? AND org_id = ? AND plan_id = ?`"),
    ("copy: the places are not copied", "internal/store/events.go", "if in.Places {", "if false {"),
    ("copy: the details are not copied", "internal/store/events.go", "if in.Details {\n\t\t\t\tif _, err", "if false {\n\t\t\t\tif _, err"),
    ("copy: the times are not copied", "internal/store/events.go", "tmpl.StartTime, tmpl.EndTime = src.StartTime, src.EndTime", "_ = src"),
    ("copy: the cells set by hand are not copied", "internal/store/events.go", "if in.Hand {", "if false {"),
    ("every week until: the step is not a week", "internal/store/events.go", "x = x.AddDate(0, 0, 7*every)", "x = x.AddDate(0, 0, 6*every)"),
    ("every few weeks: the step ignores the choice", "internal/store/events.go", "x = x.AddDate(0, 0, 7*every)", "x = x.AddDate(0, 0, 7)"),
    ("every few weeks: no upper limit", "internal/store/events.go", "if every < 1 || every > maxEveryWeeks {", "if every < 1 {"),
    ('every few weeks: adding events loses the choice', 'internal/api/plan.go', 'Until: m.Until, Every: int(m.Every), StartTime:', 'Until: m.Until, StartTime:'),
    ('every few weeks: a copy loses the choice', 'internal/api/plan.go', 'Until: m.Until, Every: int(m.Every), Times:', 'Until: m.Until, Times:'),
    ("every week until: any number of dates", "internal/store/events.go", "if len(out) > maxEventsPerCall {", "if false {"),
    ("places: 0 places can be stored", "internal/store/migrations/001_schema.sql", "CHECK (slots BETWEEN 1 AND 50)", "CHECK (slots BETWEEN 0 AND 50)"),
    ("fields: a new row is not put last", "internal/store/table.go", "oid, pid, name, n, s.stamp())", "oid, pid, name, 0, s.stamp())"),
    ("fields: a moved row is not put at its position", "internal/store/table.go", "order = insertAt(order, moved, position)", "order = append(order, moved)"),
    ("fields: deleting a row leaves a gap", "internal/store/table.go", "return renumberFields(ctx, tx, oid, pid, 0, 0)", "return nil"),
    ("fields: a negative position is accepted", "internal/store/table.go", "if position < 0 {", "if false {"),
    ('tasks: listed by name, not in their order', 'internal/store/setup.go', 'WHERE t.plan_id = ? ORDER BY COALESCE(x.position, -1), t.position, t.id`, pid)', 'WHERE t.plan_id = ? ORDER BY t.name COLLATE NOCASE`, pid)'),
    ('tasks: a new task is not put last', 'internal/store/setup.go', 'oid, pid, t.Name, t.Planned, n, sectionScope(section)[0], s.stamp())', 'oid, pid, t.Name, t.Planned, 0, sectionScope(section)[0], s.stamp())'),
    ('tasks: a moved task is not put at its position', 'internal/store/sections.go', 'renumber(ctx, tx, "task", pid, sectionScope(to), id, position)', 'renumber(ctx, tx, "task", pid, sectionScope(to), id, 1<<30)'),
    ('tasks: deleting a task leaves a gap', 'internal/store/setup.go', 'return renumber(ctx, tx, "task", pid, sectionScope(section.Int64), 0, 0)', 'return nil'),
    ("tasks: a negative position is accepted", "internal/store/sections.go", "section *int64, position int) error {\n\tif position < 0 {", "section *int64, position int) error {\n\tif false {"),
    ('tenant: a task of another organisation can be moved', 'internal/store/sections.go', 'SELECT section_id FROM task WHERE id = ? AND plan_id = ?', 'SELECT section_id FROM task WHERE id = ? AND ? > 0'),
    ("input: the tasks follow the table's order", 'internal/store/planning_data.go', 'FROM task WHERE plan_id = ? ORDER BY id`', 'FROM task WHERE plan_id = ? ORDER BY position DESC, id`'),
    ("people: listed by name, not in their order", "internal/store/store.go", "ORDER BY x.position IS NOT NULL, x.position, p.position, p.id`", "ORDER BY p.name`"),
    ("people: those without a section are not first", "internal/store/store.go", "ORDER BY x.position IS NOT NULL, x.position,", "ORDER BY x.position IS NULL, x.position,"),
    ('people: a new person is not put last', 'internal/store/store.go', 'oid, pid, p.Name, n, sec, s.stamp())', 'oid, pid, p.Name, 0, sec, s.stamp())'),
    ("people: a moved person is not put at their position", "internal/store/sections.go", "order = insertAt(order, moved, position)", "order = append(order, moved)"),
    ("people: the section a person left keeps a gap", "internal/store/sections.go", "if p.Section != section { // close", "if false { // close"),
    ('people: the section is not stored', 'internal/store/sections.go', '`UPDATE person SET section_id = ? WHERE id = ? AND plan_id = ?`, sectionScope(section)[0]', '`UPDATE person SET section_id = ? WHERE id = ? AND plan_id = ?`, nil'),
    ("people: the order ignores the section", "internal/store/sections.go", "where, args = where+` AND section_id IS ?`, append(args, section[0])", "_ = section"),
    ("people: a negative position is accepted", "internal/store/sections.go", "section int64, position int) error {\n\tif position < 0 {", "section int64, position int) error {\n\tif false {"),
    ("tenant: a person is moved into another organisation's section", "internal/store/sections.go", "if section != 0 {\n\t\t\tif _, err := sectionName", "if false {\n\t\t\tif _, err := sectionName"),
    ("tenant: another organisation's person can be moved", "internal/store/sections.go", "if err != nil {\n\t\t\treturn err\n\t\t}\n\t\tif section != 0 {", "_ = err\n\t\tif section != 0 {"),
    ('tenant: sections are listed without the org', 'internal/store/sections.go', 'FROM `+of.table+` WHERE plan_id = ? ORDER BY position, id`, []any{pid}', 'FROM `+of.table+` WHERE ? > 0 ORDER BY position, id`, []any{pid}'),
    ('tenant: a section is found without the org', 'internal/store/sections.go', 'SELECT name FROM `+of.table+` WHERE id = ? AND plan_id = ?`, id, pid)', 'SELECT name FROM `+of.table+` WHERE id = ? AND ? > 0`, id, pid)'),
    ('sections: a new section is not put last', 'internal/store/sections.go', 'oid, pid, name, n, s.stamp())', 'oid, pid, name, 0, s.stamp())'),
    ("sections: no upper limit", "internal/store/sections.go", "if n >= maxSections {", "if false {"),
    ("sections: a negative position is accepted", "internal/store/sections.go", "id int64, position int) error {\n\tif position < 0 {", "id int64, position int) error {\n\tif false {"),
    ('sections: a moved section is not put at its position', 'internal/store/sections.go', 'return renumber(ctx, tx, of.table, pid, nil, id, position)', 'return nil'),
    ("sections: deleting one leaves its people in it", "internal/store/sections.go", "SET section_id = NULL, position = position + ?", "SET position = position + ?"),
    ("sections: a deleted section's people are mixed in", "internal/store/sections.go", "position = position + ? WHERE", "position = position + 0 * ? WHERE"),
    ('sections: deleting one leaves a gap', 'internal/store/sections.go', '\t\treturn renumber(ctx, tx, of.table, pid, nil, 0, 0)', '\t\treturn nil'),
    ('sections: the same name twice', 'internal/store/migrations/012_everything_per_plan.sql', '    position   INTEGER NOT NULL,  -- the order of the headings (0, 1, ...); people without a section come first\n    created_at TEXT NOT NULL,\n    UNIQUE (plan_id, name),', '    position   INTEGER NOT NULL,  -- the order of the headings (0, 1, ...); people without a section come first\n    created_at TEXT NOT NULL,\n    UNIQUE (id, name),'),
    ("input: the people follow the table's order", 'internal/store/planning_data.go', 'FROM person WHERE plan_id = ? ORDER BY id`', 'FROM person WHERE plan_id = ? ORDER BY position DESC, id`'),
    ('sections: moving a person does nothing', 'internal/api/setup.go', 'return done[v1.MovePersonResponse](s.server, s.st.MovePerson(ctx, req.Msg.Org, req.Msg.Plan, int64(req.Msg.Id), int64(req.Msg.Section), pos))', '_ = pos\n\treturn done[v1.MovePersonResponse](s.server, nil)'),
    ("cells: a text can be locked", "internal/store/cells.go", "if in.Locked && label != \"\" {", "if false {"),
    ("cells: the lock is not stored", "internal/store/cells.go", "text, fills, in.Locked, s.stamp())", "text, fills, false, s.stamp())"),
    ("combinations: one against all keeps standard as a row", "internal/store/table.go", 'if level == "standard" {', "if false {"),
    ("combinations: one against all with nothing new is accepted", "internal/store/table.go", "if changed == 0 {", "if false {"),
    ("input: an event's own places are ignored", "internal/planner/input.go", "for task, n := range d.EventPlaces[e.ID] {", "for task, n := range map[int64]int{} {"),
    ("places: 0 places does not take the task off the event", "internal/store/table.go", "if slots == 0 {", "if false {"),
    ("input: all events share one type", "internal/planner/input.go", "typ := eid(e.ID)", "typ := \"all\""),
    ("input: places are not work", "internal/planner/input.go", "for task, n := range eventSlots(d, planned, e) {", "for task, n := range eventSlots(d, map[int64]bool{}, e) {"),
    ("view: places nobody fills are not shown", "internal/planner/view.go", "for task, n := range snap.SlotsFor(e) {", "for task, n := range snap.SlotsFor(SnapEvent{}) {"),
]

MUTATIONS: list[tuple[str, str, str, str]] = [(n, MODEL, a, b) for n, a, b in PY_MUTATIONS] + GO_MUTATIONS


GO_SOURCES = ["cmd", "gen", "internal", "web", "go.mod", "go.sum"]  # what the Go tests need
_local = threading.local()
_copies: list[Path] = []


def go_copy() -> Path:
    """This thread's own copy of the Go sources (made the first time), so that mutations can run at the same time."""
    if not hasattr(_local, "dir"):
        d = Path(tempfile.mkdtemp(prefix="tp-mut-"))
        _copies.append(d)
        for name in GO_SOURCES:
            src = REPO / name
            if src.is_dir():
                shutil.copytree(src, d / name)
            else:
                shutil.copy2(src, d / name)
        _local.dir = d
    return _local.dir


def run_tests(target: str, go_dir: Path | None = None) -> tuple[int, str]:
    """(0 = all passed; 1 = a test failed; otherwise = could not be run, for example a build error)."""
    if target.endswith(".py"):
        r = subprocess.run([sys.executable, "-m", "pytest", "-x", *TESTS], cwd=ROOT, capture_output=True, text=True, check=False)
        return r.returncode, r.stdout
    # Without a planner in the environment the two tests against the real solver are skipped (about 1.3 s each time). The rules must be caught
    # by the tests with a fake solver; a mutation only the real tests catch is to be shown as SURVIVED.
    env = {**os.environ, "DUTYPLAN_SOLVER": ""}
    r = subprocess.run(["go", "test", "-count=1", "-failfast", "./..."], cwd=go_dir or REPO, capture_output=True, text=True, check=False, env=env)
    out = r.stdout + r.stderr
    if r.returncode != 0 and ("build failed" in out or "setup failed" in out):
        return 99, out
    return r.returncode, out


def tests_pass(py: bool = True, go: bool = True) -> int:
    py_rc = run_tests(MODEL)[0] if py else 0
    go_rc = run_tests("x.go")[0] if go else 0
    return py_rc or go_rc


def since(ref: str, chosen: list[tuple[str, str, str, str]]) -> list[tuple[str, str, str, str]]:
    """The mutations whose file changed since ref (git diff ref...HEAD), and those that are new or changed in this list."""
    def git(*a: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(["git", *a], cwd=REPO, capture_output=True, text=True, check=False)
    diff = git("diff", "--name-only", f"{ref}...HEAD")
    if diff.returncode != 0:
        raise SystemExit(f"git diff against {ref} failed: {diff.stderr.strip()}")
    changed = set(diff.stdout.split())
    before: set[tuple[str, str, str, str]] = set()
    old = git("show", f"{ref}:solver/scripts/mutations.py")
    if old.returncode == 0:  # the list as it was: run what was added or changed in it
        ns: dict[str, object] = {"__name__": "mutations_before", "__file__": str(Path(__file__))}
        exec(compile(old.stdout, "mutations_before", "exec"), ns)  # noqa: S102 (our own file, from git)
        before = set(ns.get("MUTATIONS", []))  # type: ignore[arg-type]
    return [m for m in chosen if m[1] in changed or m not in before]


def main() -> int:
    # A task runner that stops us sends SIGTERM, which would end Python without the finally blocks that put the Python files back
    # (a mutation was left in model.py once, 2026-11-13). Exit normally instead, so they run.
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(143))
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--only", help="only mutations with this text in the name")
    ap.add_argument("--list", action="store_true", help="show the names and exit")
    ap.add_argument("--changed-since", metavar="REF", help="only mutations of files changed since REF, and new or changed ones")
    args = ap.parse_args()

    chosen = [m for m in MUTATIONS if not args.only or args.only.lower() in m[0].lower()]
    if args.changed_since:
        # Every pattern must still exist, run or not: a file changed outside this selection can make one OUTDATED.
        outdated = [f"OUTDATED  {n}: the pattern is not in {f}" for n, f, old, _new in MUTATIONS if old not in (REPO / f).read_text(encoding="utf-8")]
        if outdated:
            print("\n".join(outdated))
            return 1
        chosen = since(args.changed_since, chosen)
        if not chosen:
            print(f"mutations: none of their files changed since {args.changed_since}")
            return 0
    if args.list:
        print("\n".join(name for name, *_ in chosen))
        return 0
    if not chosen:
        print(f"no mutations match «{args.only}»")
        return 1

    if BACKUP.exists():  # the previous run was interrupted in the middle of a mutation
        for saved in BACKUP.iterdir():
            (REPO / saved.name.replace("__", "/")).write_text(saved.read_text(encoding="utf-8"), encoding="utf-8")
            saved.unlink()
        BACKUP.rmdir()
        print("restored files after an interrupted run")
    if tests_pass(py=any(f.endswith(".py") for _n, f, _a, _b in chosen), go=any(not f.endswith(".py") for _n, f, _a, _b in chosen)) != 0:
        print("the tests already fail without mutations; fix that first (mise run test)")
        return 1

    files = sorted({f for _n, f, _a, _b in chosen})
    originals = {f: (REPO / f).read_text(encoding="utf-8") for f in files}
    py_files = [f for f in files if f.endswith(".py")]
    if py_files:
        BACKUP.mkdir(exist_ok=True)
        for f in py_files:
            (BACKUP / f.replace("/", "__")).write_text(originals[f], encoding="utf-8")
    t0 = time.time()

    def verdict(name: str, rc: int) -> str | None:
        if rc == 1:
            return None
        if rc == 0:
            return f"SURVIVED  {name}: no test failed"
        return f"INVALID   {name}: the tests could not be run (code {rc}); a build error in the mutation?"

    def try_go(item: tuple[str, str, str, str]) -> str | None:
        name, f, old, new = item
        original = originals[f]
        if old not in original:
            return f"OUTDATED  {name}: the pattern is not in {f}"
        path = go_copy() / f
        path.write_text(original.replace(old, new, 1), encoding="utf-8")
        try:
            rc, _out = run_tests("x.go", go_copy())
        finally:
            path.write_text(original, encoding="utf-8")
        return verdict(name, rc)

    def try_py(item: tuple[str, str, str, str]) -> str | None:
        name, f, old, new = item
        original = originals[f]
        if old not in original:
            return f"OUTDATED  {name}: the pattern is not in {f}"
        (REPO / f).write_text(original.replace(old, new, 1), encoding="utf-8")
        try:
            rc, _out = run_tests(f)
        finally:
            (REPO / f).write_text(original, encoding="utf-8")
        return verdict(name, rc)

    go_items = [m for m in chosen if not m[1].endswith(".py")]
    py_items = [m for m in chosen if m[1].endswith(".py")]
    results: dict[str, str | None] = {}
    try:
        with ThreadPoolExecutor(max_workers=max(1, min(4, os.cpu_count() or 1))) as pool:
            futures = {m[0]: pool.submit(try_go, m) for m in go_items}  # Go in parallel, each in its own copy
            for m in py_items:  # Python in the repo, one at a time, while Go runs
                results[m[0]] = try_py(m)
            for name, fut in futures.items():
                results[name] = fut.result()
    finally:
        for f in py_files:
            (REPO / f).write_text(originals[f], encoding="utf-8")
        if BACKUP.exists():
            for saved in BACKUP.iterdir():
                saved.unlink()
            BACKUP.rmdir()
        for d in _copies:
            shutil.rmtree(d, ignore_errors=True)
    problems = [results[m[0]] for m in chosen if results[m[0]]]
    caught = len(chosen) - len(problems)

    for line in problems:
        print(line)
    print(f"mutations: {caught}/{len(chosen)} caught ({time.time() - t0:.0f} s)")
    return 1 if problems else 0


if __name__ == "__main__":
    raise SystemExit(main())
