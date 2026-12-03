# The demo plan

`restore.py` makes the demo plan (eight invented people, three tasks, sixteen Sundays from the coming one, answers that stay
the same from night to night) and puts it in place of a plan through an edit link, with `PlanService/RestorePlan`. Its name,
address and links stay; what visitors changed and the drafts they made are gone. Only the standard library, so the server's
image runs it with its own Python; the image has it at `/usr/local/share/dutyplan/demo-restore.py`.

```sh
python3 demo/restore.py --print                        # the plan file
python3 demo/restore.py https://<server>/s/<token>     # replace that link's plan with the demo
```

## On a server

1. Signed in, make an organisation for the demo (for example «Demo») and a plan in it.
2. *Share* → *Can edit*, never running out; copy the link.
3. Start the server with `--demo-url <the link>` (or `DUTYPLAN_DEMO_URL`): the start page offers *Try the demo*. Everyone who
   opens it can change that plan, and only that plan, without an account.
4. Put it back every night, for example with a systemd timer that runs
   `podman exec <container> python3 /usr/local/share/dutyplan/demo-restore.py <the link>`.

Keep the link where only the timer reads it, as any edit link; it is on the start page anyway, so it is not a secret, but a new
link (delete the old one) is the way to shut out someone who misuses it.
