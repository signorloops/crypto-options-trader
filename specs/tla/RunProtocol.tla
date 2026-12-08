------------------------------ MODULE RunProtocol ------------------------------
(***************************************************************************)
(* Cross-run / cross-day protocol of the live loop.                        *)
(*                                                                         *)
(* Code being modelled                                                     *)
(*   run_trade/executor.py _resolve_strategy_target (refuse / reuse /      *)
(*                         committed strategy / cold start),               *)
(*                         _execute_live_target (confirmed / partial)      *)
(*   run_trade/session.py  _persist_live_state (partial and adopt do NOT   *)
(*                         advance the strategy), adopt_live_state         *)
(*   execution/live_state.py positions_match (expired options ignored)     *)
(*   execution/strategy_state.py reconcile_strategy_to_actual              *)
(*   execution/lock.py     flock: runs are serialized, so one process      *)
(*                                                                         *)
(* Abstraction: a book is a set of legs {put, call, perp}. Options opened  *)
(* on day d expire at d+1 08:00 (weekly vs daily does not matter here).    *)
(* The exchange cash-settles expired options; the perp takeover / call-away *)
(* is done by the bot in the next decision (strategy/wheel_lifecycle.py).  *)
(*                                                                         *)
(* Property: a decision taken from the committed strategy must reason      *)
(* about the positions that actually exist on the exchange.                *)
(***************************************************************************)
EXTENDS Integers, FiniteSets, TLC

CONSTANTS
    FIX,      \* FALSE = code as of 1df3dce; TRUE = strategy/exchange consistency check
    PARTIALS, \* FALSE = isolate the crash + --adopt-state path
    MaxDay

Legs    == {"put", "call", "perp"}
Options == {"put", "call"}
Days    == 1..MaxDay
NoFile  == [status |-> "none"]

VARIABLES
    day,      \* current decision day
    itmAt,    \* itmAt[d]: options expiring at d 08:00 settled ITM (market, fixed up front)
    exch,     \* positions on the exchange
    st,       \* live_state.json (NoFile or a record)
    pc,       \* idle | exec
    target,   \* target of the run in progress
    dec       \* last decision, kept for the invariant
vars == <<day, itmAt, exch, st, pc, target, dec>>

(* --- Wheel, abstracted (strategy/wheel.py run_wheel_day) --- *)
Settle(b, a) ==                 \* legs of a book committed on day a, settled at a+1
    LET hit      == itmAt[a + 1]
        takeover == "put" \in b /\ hit /\ "perp" \notin b
        callaway == "call" \in b /\ hit /\ "perp" \in b
    IN ((b \ Options) \cup (IF takeover THEN {"perp"} ELSE {}))
          \ (IF callaway THEN {"perp"} ELSE {})
NewLegs(b)          == IF "perp" \in b THEN b \cup {"call"} ELSE b \cup {"put"}
Propose(b, asOf, d) == IF asOf < d THEN NewLegs(Settle(b, asOf)) ELSE NewLegs(b)

(* What the exchange should hold on day d for a book recorded on day a.   *)
ExchView(b, a, d) == IF a < d THEN b \ Options ELSE b

(* positions_match(live_state.actual_positions, exchange)                  *)
Match(s) == ExchView(s.actual, s.day, day) = exch

(* reconcile_strategy_to_actual: keep strategy legs that exist, perp from  *)
(* the exchange; it never ADDS legs the strategy does not know about.      *)
Reconcile(b, a) == (b \cap a \cap Options) \cup (a \cap {"perp"})

Between(a, b) == { x \in SUBSET Legs : (a \cap b) \subseteq x /\ x \subseteq (a \cup b) }

Init ==
    /\ day = 1
    /\ itmAt \in [1..(MaxDay + 1) -> BOOLEAN]
    /\ exch = {}
    /\ st = NoFile
    /\ pc = "idle"
    /\ target = {}
    /\ dec = [kind |-> "none"]

-----------------------------------------------------------------------------
(* run_strategy(execute=True) up to the target; refusals are stutters.     *)
Decide ==
    /\ pc = "idle"
    /\ LET refuse ==
               \/ (st.status = "none" /\ exch # {})          \* "请先运行 --adopt-state"
               \/ (st.status # "none" /\ ~Match(st))        \* "本地状态与交易所仓位不一致"
               \* FIX: _check_strategy_basis -- the committed strategy must be the
               \* exchange book (expired options aside), except a same-day partial redo
               \/ (FIX /\ st.status # "none" /\ st.hasStrat
                       /\ ~(st.status = "partial" /\ st.day = day)
                       /\ ExchView(st.strat, st.stratDay, day) # exch)
           reuse == st.status = "confirmed" /\ st.day = day  \* one_decision_per_day
           kind  == IF reuse THEN "reuse"
                    ELSE IF st.status # "none" /\ st.hasStrat THEN "strategy"
                    ELSE "cold"
           tgt   == CASE kind = "reuse"    -> st.desired
                      [] kind = "strategy" -> Propose(st.strat, st.stratDay, day)
                      [] OTHER             -> Propose(exch, day, day)   \* strategy_from_positions
       IN /\ ~refuse
          /\ target' = tgt
          /\ dec' = [kind  |-> kind,
                     book  |-> IF kind = "strategy" THEN st.strat ELSE exch,
                     asOf  |-> IF kind = "strategy" THEN st.stratDay ELSE day,
                     day   |-> day,
                     exch  |-> exch,
                     redo  |-> st.status = "partial" /\ st.day = day]
          /\ pc' = "exec"
    /\ UNCHANGED <<day, itmAt, exch, st>>

ProposedStrat == IF dec.kind = "reuse"
                 THEN IF st.hasStrat THEN st.strat ELSE {}   \* reuse returns live_state.strategy
                 ELSE target

ExecConfirmed ==
    /\ pc = "exec"
    /\ exch' = target
    /\ LET commit == dec.kind # "reuse" \/ st.hasStrat
       IN st' = [status   |-> "confirmed",
                 day      |-> day,
                 desired  |-> target,
                 actual   |-> target,
                 hasStrat |-> commit \/ (st.status # "none" /\ st.hasStrat),
                 strat    |-> IF commit THEN Reconcile(ProposedStrat, target) ELSE st.strat,
                 stratDay |-> IF commit THEN day ELSE st.stratDay]
    /\ pc' = "idle"
    /\ UNCHANGED <<day, itmAt, target, dec>>

(* _execute_live_target's two except-branches: an order leg failed        *)
(* (e # target), or every order filled but reconcile / commit raised      *)
(* (e = target). Both persist status=partial without advancing strategy.  *)
ExecPartial ==
    /\ PARTIALS
    /\ pc = "exec"
    /\ \E e \in Between(exch, target) :
         /\ exch' = e
         /\ st' = [status   |-> "partial",
                   day      |-> day,
                   desired  |-> target,
                   actual   |-> e,
                   hasStrat |-> st.status # "none" /\ st.hasStrat,
                   strat    |-> IF st.status # "none" THEN st.strat ELSE {},
                   stratDay |-> IF st.status # "none" THEN st.stratDay ELSE day]
    /\ pc' = "idle"
    /\ UNCHANGED <<day, itmAt, target, dec>>

(* SIGKILL / cron timeout / Ctrl-C (BaseException is not caught) / power   *)
(* loss losing the last save: orders went out, nothing was persisted.      *)
ExecCrash ==
    /\ pc = "exec"
    /\ \E e \in Between(exch, target) : exch' = e
    /\ pc' = "idle"
    /\ UNCHANGED <<day, itmAt, st, target, dec>>

(* --adopt-state (operator). current: strategy kept as-is (commit_strategy *)
(* =False). FIX: keep it only if it is the exchange book, else drop it so   *)
(* the next run rebuilds from the exchange (strategy_from_positions).       *)
Adopt ==
    /\ pc = "idle"
    /\ st' = [status   |-> "confirmed",
              day      |-> day,
              desired  |-> exch,
              actual   |-> exch,
              hasStrat |-> st.status # "none" /\ st.hasStrat
                           /\ (FIX => ExchView(st.strat, st.stratDay, day) = exch),
              strat    |-> IF st.status # "none" THEN st.strat ELSE {},
              stratDay |-> IF st.status # "none" THEN st.stratDay ELSE day]
    /\ UNCHANGED <<day, itmAt, exch, pc, target, dec>>

NewDay ==                          \* 08:00 UTC: exchange settles every live option
    /\ pc = "idle"
    /\ day < MaxDay
    /\ day' = day + 1
    /\ exch' = exch \ Options
    /\ UNCHANGED <<itmAt, st, pc, target, dec>>

Next == Decide \/ ExecConfirmed \/ ExecPartial \/ ExecCrash \/ Adopt \/ NewDay
Spec == Init /\ [][Next]_vars

-----------------------------------------------------------------------------
(* R1: a decision from the committed strategy reasons about the real book. *)
(* Exception: same-day redo after a partial: the strategy is still the     *)
(* start-of-day book, so re-proposing the same day reproduces the same      *)
(* target and the run converges (design choice C3).                        *)
SoundBasis ==
    dec.kind = "strategy" =>
        (ExchView(dec.book, dec.asOf, dec.day) = dec.exch \/ dec.redo)

=============================================================================
