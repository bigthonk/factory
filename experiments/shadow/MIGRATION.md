# Moving to a new dispatcher

This is a checklist for an operator. Fill it in privately: worker names, access details and real decision streams stay out of this repository. Its `.gitignore` already excludes `.local/`, which is a convenient place for them.

One rule holds throughout: **only one dispatcher can act on the queue at any time.** During the comparison that is the existing one.

`compare.py` cannot enforce any of this. It only reads files that you give it.

## Checks before the comparison

- [ ] Name the component that assigns work today, and how you would see a second one running.
- [ ] Give the proposed dispatcher its own identity with read-only access. On a disposable project, try to claim an issue, merge and deploy with that identity, and confirm that each is refused. Give it the same role on the real project and check its effective permissions there too, since a refusal on one project says nothing about another.
- [ ] Confirm that the proposed dispatcher records decisions to a file and has no route to start a worker.
- [ ] Freeze each snapshot in a file before either dispatcher reads it. Record its checksum and confirm that both read that version.
- [ ] Confirm that each stream was written by its own dispatcher. A copied stream always matches.
- [ ] Set a spending limit for the proposed dispatcher if its planning uses paid services.
- [ ] Save the existing dispatcher's configuration, and rehearse the rollback below on a disposable project.
- [ ] Write down who can stop the comparison, who can approve a switch, how many snapshots you need and what timing tolerance you accept.

## During the comparison

Run `compare.py` on every pass and keep the inputs and the report together. Record how many snapshots you compared and how many you could not. For each difference, write down which dispatcher was right and why. A difference can be an improvement, but it needs an explanation.

## Stop conditions

Stop the proposed dispatcher and investigate if any of these happens:

- It changes anything outside its own decision file.
- A second dispatcher is found acting on the queue.
- The report flags a duplicate claim, a missed blocker or absent evidence in the proposed stream.
- `compare.py` exits with code 2, or the two dispatchers read different snapshots.
- A difference has no explanation by the time the next review is due.
- The existing dispatcher slows down or fails while the comparison is running.
- The spending limit is reached.

A flag in the existing stream is a problem in the live workflow. Handle it there, and do not count that snapshot toward the switch.

## Switching

A switch is a separate decision by the operator, based on the recorded comparisons. Try it on one disposable project first.

1. Pause the existing dispatcher. Confirm that it makes no new claims for one full pass.
2. List its active claims and let their owners finish. Do not reassign them.
3. Remove the existing dispatcher's permission to claim work, and keep its configuration.
4. Only then give the proposed dispatcher permission to claim work.
5. Watch for the stop conditions. The first one no longer applies, but any action beyond claiming approved work still counts.

## Rollback

During the comparison, the proposed dispatcher should have changed nothing, but check before relying on that:

1. Stop the proposed dispatcher and remove its access.
2. Look for anything its identity changed, such as claims, workers, comments, merges or deployments.
3. Stop any worker it started, then release that worker's claim. A claim left behind would keep the existing dispatcher from picking up the issue.
4. Confirm that the existing dispatcher is still making decisions. If it slowed down or failed, restore its saved configuration and check again.

If step 2 finds nothing and the existing dispatcher is healthy, there is nothing to restore.

After a switch:

1. Stop the new dispatcher and remove its permission to claim work.
2. Confirm that it makes no new claims for one full pass. If you cannot confirm this, do not continue to step 5.
3. List the claims it made. For each one, let the worker finish or stop the worker and release the claim.
4. Check that no issue has two claims and that every active claim has a running worker.
5. Restore the existing dispatcher's saved configuration and permission, then start it.
6. Take a new snapshot after its first pass. Check that it picked up released issues and left active claims alone.
7. Keep the snapshots, streams and reports, and write down what triggered the rollback.

Neither list undoes work that already merged or deployed. Review it separately.
