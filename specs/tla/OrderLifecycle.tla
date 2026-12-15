---------------------------- MODULE OrderLifecycle ----------------------------
(***************************************************************************)
(* One order leg against an asynchronous exchange.                         *)
(*                                                                         *)
(* Code being modelled                                                     *)
(*   deribit/executor.py   _execute_single_order / _handle_order_exception *)
(*                         / _handle_not_confirmed / _record_fill          *)
(*   execution/orders.py   wait_for_order_fill / _try_cancel /             *)
(*                         _resolved_after_cancel / _terminal_failure /    *)
(*                         _capture_partial_fill / reconcile_after_transient*)
(*   deribit/rest.py       no transport-level retry for read timeouts/5xx  *)
(*                                                                         *)
(* Contract the code states ("filled or cancelled", audit D4):             *)
(*   when the leg returns, the order is not live on the exchange, and      *)
(*   whatever filled is in confirmed_orders.                               *)
(***************************************************************************)
EXTENDS Integers, TLC

CONSTANTS
    FIX,           \* FALSE = code as of 1df3dce; TRUE = proposed reconciliation
    LATE_LANDING,  \* TRUE = a timed-out submit may reach the matcher later
    Q              \* order amount in grid units (2 => a partial fill is 1)

VARIABLES
    ex,        \* exchange order: [st |-> none/open/filled/cancelled, filled |-> 0..Q]
    inflight,  \* submit still in flight inside the exchange
    pc,        \* client program counter
    pollErr,   \* consecutive get_order_state failures (poll_error_retries = 3)
    rec,       \* filled amount written to plan.confirmed_orders
    outcome    \* leg outcome seen by _execute_orders
vars == <<ex, inflight, pc, pollErr, rec, outcome>>

Land(f) == [st |-> IF f = Q THEN "filled" ELSE "open", filled |-> f]

Init ==
    /\ ex = [st |-> "none", filled |-> 0]
    /\ inflight = FALSE
    /\ pc = "submit"
    /\ pollErr = 0
    /\ rec = 0
    /\ outcome = "none"

Finish(o, r) == pc' = "done" /\ outcome' = o /\ rec' = r
Goto(l)      == pc' = l /\ UNCHANGED <<rec, outcome>>

-----------------------------------------------------------------------------
(* Exchange-side events: they can happen at any time, also after return.   *)
ExFill ==
    /\ ex.st = "open"
    /\ \E f \in (ex.filled + 1)..Q : ex' = Land(f)
    /\ UNCHANGED <<inflight, pc, pollErr, rec, outcome>>

ExCancel ==                 \* MMP / exchange-side cancel
    /\ ex.st = "open"
    /\ ex' = [ex EXCEPT !.st = "cancelled"]
    /\ UNCHANGED <<inflight, pc, pollErr, rec, outcome>>

ExLand ==                   \* a submit that timed out on our side lands now
    /\ inflight
    /\ \E f \in 0..Q : ex' = Land(f)
    /\ inflight' = FALSE
    /\ UNCHANGED <<pc, pollErr, rec, outcome>>

-----------------------------------------------------------------------------
(* private/buy|sell. Limit prices are marketable (ask*(1+offset)), so an   *)
(* order can be fully filled by the time the response is produced.         *)
Submit ==
    /\ pc = "submit"
    /\ UNCHANGED pollErr
    /\ \/ \E f \in 0..Q :                      \* accepted, response received
            /\ ex' = Land(f) /\ inflight' = FALSE
            /\ IF f = Q THEN Finish("FILLED", Q) ELSE Goto("poll")
       \/ \E f \in 0..Q :                      \* accepted, response lost (read timeout / 5xx)
            /\ ex' = Land(f) /\ inflight' = FALSE
            /\ Goto("reconcile")
       \/ \E f \in 0..Q :                      \* P3-3: missing id / malformed response
            /\ ex' = Land(f) /\ inflight' = FALSE
            /\ IF FIX THEN Goto("malformed") ELSE Finish("HARDFAIL", 0)
       \/ /\ ex' = ex /\ inflight' = FALSE     \* rejected before the matcher (5xx)
          /\ Goto("reconcile")
       \/ /\ LATE_LANDING                      \* still queued at the gateway
          /\ ex' = ex /\ inflight' = TRUE
          /\ Goto("reconcile")

(* wait_for_order_fill polling loop *)
PollOk ==
    /\ pc = "poll"
    /\ pollErr' = 0
    /\ UNCHANGED <<ex, inflight>>
    /\ CASE ex.st = "filled"    -> Finish("FILLED", ex.filled)
         [] ex.st = "cancelled" -> IF ex.filled > 0
                                   THEN Finish("SKIPPED", ex.filled)   \* OrderNotConfirmed(partial)
                                   ELSE Finish("HARDFAIL", 0)         \* plain RuntimeError
         [] OTHER               -> UNCHANGED <<pc, rec, outcome>>

PollErr ==
    /\ pc = "poll"
    /\ pollErr' = pollErr + 1
    /\ IF pollErr + 1 >= 3 THEN Goto("cancel") ELSE UNCHANGED <<pc, rec, outcome>>
    /\ UNCHANGED <<ex, inflight>>

Timeout ==
    /\ pc = "poll"
    /\ Goto("cancel")
    /\ UNCHANGED <<ex, inflight, pollErr>>

(* _try_cancel *)
CancelReq ==
    /\ pc = "cancel"
    /\ UNCHANGED <<inflight, pollErr>>
    /\ \/ /\ ex.st = "open"                     \* cancel ok -> returns None
          /\ ex' = [ex EXCEPT !.st = "cancelled"]
          /\ Goto("capture")
       \/ /\ ex.st # "open" /\ ex' = ex          \* not_open_order -> re-check
          /\ Goto("recheck")
       \/ /\ ex' = ex                            \* transport error, cancel never arrived
          /\ Goto("recheck")
       \/ /\ ex.st = "open"                     \* cancel applied, response lost
          /\ ex' = [ex EXCEPT !.st = "cancelled"]
          /\ Goto("recheck")

(* _try_cancel's get_order_state re-check, then _resolved_after_cancel *)
Recheck ==
    /\ pc = "recheck"
    /\ UNCHANGED <<ex, inflight, pollErr>>
    /\ \/ CASE ex.st = "filled"    -> Finish("FILLED", ex.filled)
            [] ex.st = "cancelled" -> IF ex.filled > 0
                                      THEN Finish("SKIPPED", ex.filled)
                                      ELSE Finish("HARDFAIL", 0)
            [] OTHER               -> Finish(IF FIX THEN "UNKNOWN" ELSE "HARDFAIL", 0)
       \/ Finish(IF FIX THEN "UNKNOWN" ELSE "HARDFAIL", 0)       \* re-check failed too

(* _capture_partial_fill after a successful cancel *)
Capture ==
    /\ pc = "capture"
    /\ UNCHANGED <<ex, inflight, pollErr>>
    /\ \/ Finish("SKIPPED", ex.filled)
       \/ Finish(IF FIX THEN "UNKNOWN" ELSE "SKIPPED", 0)        \* query failed -> partial_fill=None

(* reconcile_after_transient (current): open-order lookup failure is       *)
(* treated as "nothing open"; cancel failure is swallowed; fills are never *)
(* looked up. The leg is SKIPPED with nothing recorded.                    *)
ReconcileCurrent ==
    /\ ~FIX
    /\ pc = "reconcile"
    /\ UNCHANGED <<inflight, pollErr>>
    /\ \/ /\ IF ex.st = "open"
             THEN \/ ex' = [ex EXCEPT !.st = "cancelled"]
                  \/ ex' = ex                              \* cancel raised, swallowed
             ELSE ex' = ex
          /\ Finish("SKIPPED", 0)
       \/ /\ ex' = ex                                      \* lookup raised -> []
          /\ Finish("SKIPPED", 0)

(* Lookup failure / surviving order => UNKNOWN (barrier + abort).         *)
(* then sweep this label's trades (get_user_trades_by_instrument filtered  *)
(* on label, or get_order_history_by_instrument) and record what filled.   *)
ReconcileFix ==
    /\ FIX
    /\ pc \in {"reconcile", "malformed"}
    /\ UNCHANGED <<inflight, pollErr>>
    /\ \/ ex' = ex /\ Goto("abortSweep")                    \* lookup failed
       \/ /\ ex.st = "open"
          /\ \/ ex' = [ex EXCEPT !.st = "cancelled"] /\ Goto(IF pc = "malformed" THEN "abortSweep" ELSE "sweep")
             \/ ex' = ex /\ Goto("abortSweep")              \* cancel failed
       \/ ex.st # "open" /\ ex' = ex /\ Goto(IF pc = "malformed" THEN "abortSweep" ELSE "sweep")

Sweep ==
    /\ pc \in {"sweep", "abortSweep"}
    /\ UNCHANGED <<ex, inflight, pollErr>>
    /\ \/ Finish(IF pc = "abortSweep" THEN "UNKNOWN" ELSE IF ex.filled = Q THEN "FILLED" ELSE "SKIPPED",
                 IF ex.st = "open" THEN 0 ELSE ex.filled)
       \/ Finish("UNKNOWN", 0)

Done == pc = "done" /\ UNCHANGED <<pc, pollErr, rec, outcome>> /\ UNCHANGED <<ex, inflight>>

Next ==
    \/ ExFill \/ ExCancel \/ ExLand
    \/ Submit \/ PollOk \/ PollErr \/ Timeout
    \/ CancelReq \/ Recheck \/ Capture
    \/ ReconcileCurrent \/ ReconcileFix \/ Sweep
    \/ Done

Spec == Init /\ [][Next]_vars

-----------------------------------------------------------------------------
TypeOK ==
    /\ ex.st \in {"none", "open", "filled", "cancelled"}
    /\ ex.filled \in 0..Q
    /\ rec \in 0..Q
    /\ outcome \in {"none", "FILLED", "SKIPPED", "HARDFAIL", "UNKNOWN"}

Returned == pc = "done" /\ outcome # "UNKNOWN"   \* UNKNOWN is an explicit "don't know"

(* Even a successful sweep cannot turn a malformed reply into permission to proceed. *)
MalformedStops == [][(pc \in {"malformed", "abortSweep"}) /\ pc' = "done" => outcome' = "UNKNOWN"]_vars

(* L1: "filled or cancelled": nothing of ours is still live on return      *)
NoOrphanOnReturn == Returned => (ex.st # "open" /\ ~inflight)

(* L2: every fill that landed is recorded (premium pool / entry_mark)     *)
FillsAccounted == (Returned /\ ex.st # "open" /\ ~inflight) => rec = ex.filled

(* L3: FILLED is never a false positive (the Phase-B barrier relies on it) *)
FilledIsTrue == (pc = "done" /\ outcome = "FILLED") => ex.filled = Q
=============================================================================
