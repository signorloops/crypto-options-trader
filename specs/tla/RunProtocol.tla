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
(*   execution/strategy_state.py reconcile_strategy_to_actual,             *)
(*                         converge_partial_strategy (P1-1 convergence)    *)
(*   run_trade/convergence.py converge_live_state (both entry points)      *)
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
    CONVERGE, \* TRUE = review P1-1: a partial is converged the next day instead of
              \* refused, adopt rebuilds the strategy leg by leg instead of dropping it
              \* (only meaningful with FIX = TRUE)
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
    st,       \* live_state.json (NoFile or a record); hasPend / pend = pending_strategy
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

(* --- converge_partial_strategy, abstracted (CONVERGE) ------------------ *)
(* The code rebuilds the book leg by leg from the exchange and keeps each  *)
(* leg's own expiry; a model book has one asOf day. On every path where    *)
(* the model converges, the exchange holds no live option (Match after a   *)
(* NewDay strips them; Adopt falls back to the exchange view otherwise),   *)
(* so all options in a converged book are expired and only its perp part   *)
(* is visible to ExchView / SoundBasis. What the expired legs are for:     *)
(*   CvHeld: options held when the partial run was recorded and settled    *)
(*           since -- the strategy has not settled them yet; kept only     *)
(*           while the exchange perp still equals the recorded one (a lost *)
(*           run may already have converted them, F4 counter-example A)    *)
(*   CvRedo: committed options that expired before the partial run; kept   *)
(*           (re-settled, the conversion repeated one day late) only when  *)
(*           the exchange perp equals the committed one and not the        *)
(*           pending one, i.e. the partial run's conversion did not fill   *)
(* The boolean perp hides quantities, so "never convert twice" is checked  *)
(* by unit tests (tests/test_partial_convergence.py), not here.            *)
CvStrat(s)  == IF s.hasStrat THEN s.strat ELSE {}
CvPend(s)   == s.status = "partial" /\ s.hasPend
CvBaseS0(s) == /\ ("perp" \in exch) = ("perp" \in CvStrat(s))
               /\ ~(CvPend(s) /\ ("perp" \in exch) = ("perp" \in s.pend))
CvHeld(s)   == IF s.day < day /\ ("perp" \in exch) = ("perp" \in s.actual)
               THEN s.actual \cap Options ELSE {}
CvRedo(s)   == IF CvBaseS0(s) /\ s.stratDay < s.day THEN CvStrat(s) \cap Options ELSE {}
CvBook(s)   == exch \cup CvHeld(s) \cup CvRedo(s)
CvDay(s)    == IF CvRedo(s) # {} THEN s.stratDay ELSE s.day

(* Next-day convergence applies to a partial recorded on an earlier day.   *)
Converging == /\ CONVERGE
              /\ st.status = "partial"
              /\ st.day < day
              /\ (st.hasStrat \/ st.hasPend)

(* run_strategy(execute=True) refuses (a stutter) when this holds.         *)
Refuse ==
    \/ (st.status = "none" /\ exch # {})          \* "请先运行 --adopt-state"
    \/ (st.status # "none" /\ ~Match(st))        \* "本地状态与交易所仓位不一致"
    \* FIX: _check_strategy_basis -- the committed strategy must be the
    \* exchange book (expired options aside), except a same-day partial redo
    \* and (CONVERGE) a partial from an earlier day, which is converged first
    \/ (FIX /\ st.status # "none" /\ st.hasStrat
            /\ ~(st.status = "partial" /\ st.day = day)
            /\ ~Converging
            /\ ExchView(st.strat, st.stratDay, day) # exch)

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
(* CONVERGE: _converge_partial_basis persists the converged book (status / *)
(* day / actual untouched) before deciding from it.                        *)
Decide ==
    /\ pc = "idle"
    /\ ~Refuse
    /\ LET reuse == st.status = "confirmed" /\ st.day = day  \* one_decision_per_day
           kind  == IF reuse THEN "reuse"
                    ELSE IF Converging \/ (st.status # "none" /\ st.hasStrat) THEN "strategy"
                    ELSE "cold"
           book  == IF Converging THEN CvBook(st)
                    ELSE IF kind = "strategy" THEN st.strat ELSE exch
           asOf  == IF Converging THEN CvDay(st)
                    ELSE IF kind = "strategy" THEN st.stratDay ELSE day
           tgt   == CASE kind = "reuse"    -> st.desired
                      [] kind = "strategy" -> Propose(book, asOf, day)
                      [] OTHER             -> Propose(exch, day, day)   \* strategy_from_positions
       IN /\ target' = tgt
          /\ dec' = [kind  |-> kind,
                     book  |-> book,
                     asOf  |-> asOf,
                     day   |-> day,
                     exch  |-> exch,
                     redo  |-> st.status = "partial" /\ st.day = day]
          /\ st' = IF Converging
                   THEN [st EXCEPT !.hasStrat = TRUE, !.strat = CvBook(st),
                                   !.stratDay = CvDay(st), !.hasPend = FALSE, !.pend = {}]
                   ELSE st
          /\ pc' = "exec"
    /\ UNCHANGED <<day, itmAt, exch>>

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
                 stratDay |-> IF commit THEN day ELSE st.stratDay,
                 hasPend  |-> FALSE,
                 pend     |-> {}]
    /\ pc' = "idle"
    /\ UNCHANGED <<day, itmAt, target, dec>>

(* _execute_live_target's two except-branches: an order leg failed        *)
(* (e # target), or every order filled but reconcile / commit raised      *)
(* (e = target). Both persist status=partial without advancing strategy,  *)
(* and keep the run's proposal as pending_strategy (None after a reuse    *)
(* without a committed strategy).                                         *)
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
                   stratDay |-> IF st.status # "none" THEN st.stratDay ELSE day,
                   hasPend  |-> dec.kind # "reuse" \/ st.hasStrat,
                   pend     |-> ProposedStrat]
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
(* CONVERGE: an inconsistent strategy is rebuilt leg by leg instead; the    *)
(* rebuild can fail (no index price / cache, unrepresentable position) and  *)
(* then the strategy is dropped as before. With live options on the        *)
(* exchange the model keeps just the exchange view (the code also keeps the *)
(* expired legs, which SoundBasis cannot see).                              *)
AdoptBook(s) == IF exch \cap Options = {} THEN CvBook(s) ELSE exch
AdoptDay(s)  == IF exch \cap Options = {} THEN CvDay(s) ELSE day

Adopt ==
    /\ pc = "idle"
    /\ \E rebuilt \in BOOLEAN :
         LET had  == st.status # "none" /\ st.hasStrat
             keep == had /\ ExchView(st.strat, st.stratDay, day) = exch
             cv   == CONVERGE /\ rebuilt /\ had /\ ~keep
         IN st' = [status   |-> "confirmed",
                   day      |-> day,
                   desired  |-> exch,
                   actual   |-> exch,
                   hasStrat |-> had /\ (FIX => (keep \/ cv)),
                   strat    |-> IF cv THEN AdoptBook(st)
                                ELSE IF st.status # "none" THEN st.strat ELSE {},
                   stratDay |-> IF cv THEN AdoptDay(st)
                                ELSE IF st.status # "none" THEN st.stratDay ELSE day,
                   hasPend  |-> FALSE,
                   pend     |-> {}]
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

(* R2 (review P1-1): a partial whose record still matches the exchange is  *)
(* never refused on a later day -- otherwise the strategy (and its strict  *)
(* force-reduce) stays off until an operator runs --adopt-state.           *)
(* Precondition (review B2, documented in specs/tla/README.md): this      *)
(* assumes automatic convergence always succeeds. The implementation is   *)
(* weaker: convergence can fail (long perp, two same-side long options,   *)
(* an unknown live contract, market data unavailable, or a converged book *)
(* that still mismatches) and then the run is refused as before. A redo   *)
(* leg without its delivery price is NOT a convergence failure (review    *)
(* B-3): convergence succeeds and the run fails later, in propose, which  *)
(* Refuse does not model. The model has neither branch; the assertion     *)
(* below is unchanged.                                                    *)
NoStaleRefusal ==
    (pc = "idle" /\ st.status = "partial" /\ st.day < day /\ Match(st)) => ~Refuse

=============================================================================
