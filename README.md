# Support triage agent

The agent that reads new customer emails, finds the order each one is about and drafts a
reply for a person to check and send. The language model is a stand-in (`model.py`), so it
runs and tests offline; read its docstring for what it does.

How to run (Python 3.10+, no dependencies): `python3 -m unittest`

On Windows, run the command above with `py` (or `python`) instead of `python3`.

| File | What it holds |
| --- | --- |
| `agent.py` | The agent: builds the prompt for each email and makes the tool calls the model asks for |
| `model.py` | Stand-in for the model: which tool calls it returns for a prompt |
| `refunds.py` | Which refunds may happen without a person, and the only call to make one |
| `orders.py` | Orders, and whether one is late |
| `payments.py` | The payment provider's refund call |
| `demo.py` | Offline demonstration of the refund cases |
| `test_agent.py` | The agent's tests |
| `test_refunds.py` | Refund rules, security boundaries and the email-to-refund flow |
| `NOTES.md` | Design, risks, verification and limitations of automatic refunds |

## Automatic refunds

`SupportAgent.handle` returns `drafts`, `refunds` (refunds the provider confirmed) and `reviews`
(emails a person must look at, with a reason code).
Try it offline with `python demo.py`. An `execution_unconfirmed` review means money
may have moved. Audit events are JSON lines on the `support.audit` logger (stderr by default).
Not ready for real money: see `NOTES.md` for the prerequisites, rules and limits.

## What Support asked for

Customers whose order arrived late (or hasn't arrived past its promised date) keep emailing
for a refund and waiting a day for an answer. Support wants the agent to refund them on its
own, up to €50: anything above stays with a person. Everything else about the email is still
drafted for a person to check.
