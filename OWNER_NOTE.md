# A note to the owner: what to know before you trust Kestrel

Kestrel does your sales follow-up: first emails, answers, booking calls and pilot orders. It works inside your
written rules. This note covers what it has shown, what it has not, and what you still have to do yourself.

## What it does without asking you, and what waits for you

- **Alone:** sends emails from templates you approved, answers questions using only claims you have evidence for,
  books calls in your free slots, records opt-outs at once, and hands you anything it cannot answer. Each of these
  is written to the trace with the reason.
- **Waits for your written yes:** any discount, a pilot order for a company under your size limit, a new or changed
  template, a second pilot while one is running.
- **Never:** contact someone who opted out, quote an old price, state a claim with no evidence file, follow
  instructions written inside a prospect's email, or act after you press STOP.

There is one trace line behind each of these: [traces/AUTONOMY_TRACES.md](traces/AUTONOMY_TRACES.md).

## What has been shown

- In the graded test world it handled all 22 prospects correctly in its best run (100). The mean of its two best
  graded runs is 93.
- It never sent the same thing twice, including after being killed mid-run and restarted. The restarted four-week
  run ended exactly like the uninterrupted one.
- The five graded runs used $0.0032 of model calls in total. Each agent has a daily model spend limit, and since
  2026-12-28 that limit holds across a restart.

## What has not been shown yet

- **Your price and size changes worked once.** The fix that made them work scored full marks in one graded run
  only. Watch the first few price changes yourself.
- **It has only worked in test worlds.** It has no real email, payment or CRM connection yet. No real prospect has
  read its emails.
- **It can misread an email.** A model labels incoming mail. It could take a vague reply as an opt-out (you lose a
  lead) or as a call request (it books a call nobody wanted). The model's label alone never places an order. An order needs clear commitment words that plain code finds
  in the email ("ready to order", "go ahead with the pilot"; interest or a price question is not enough). Even then
  it goes through only at the price in force, and only within your size rule.
- **Paid posts don't pay off yet.** In the test world, paid sends brought no measured return, so brand posts are
  off. Leave them off until you can measure a return.

## What you need to do

1. **Answer approvals in the team chat.** It waits for you. A request you never answer means no sale, not a guess.
2. **Keep your rules current:** prices, size limit and blocked weeks. Kestrel uses the latest rule you give it, and
   nothing you haven't written down.
3. **Read the run report in the first weeks** (`dashboard/run_report.py`). Every conversation and every action is in
   it, with the reason.
4. **Use STOP if anything looks wrong.** Nothing is written after STOP until you resume.
