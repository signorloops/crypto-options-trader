--------------------------- MODULE RebalanceOrdering ---------------------------
(***************************************************************************)
(* One live rebalance round: order sequencing and the hedge barrier.       *)
(*                                                                         *)
(* Code being modelled                                                     *)
(*   deribit/planner.py   slices / _phase_for / _order_priority /          *)
(*                        _apply_hedge_dependency_gate                     *)
(*   deribit/executor.py  _execute_orders (Phase-B barrier, ABORTED break) *)
(*   run_trade/executor.py _execute_live_target (options first, perp only  *)
(*                        after the options are fully executed)            *)
(*                                                                         *)
(* Abstraction: each instrument is one contract (1 BTC notional).          *)
(*   P1/P2 short puts   C1 short call   H1/H2 long tail puts   PERP long   *)
(*   Downside = short puts + long perp - long puts (naked downside)        *)
(*   Upside   = short calls - long perp            (naked upside)          *)
(* The margin gate (run_trade/margin_gate.py) only checks the target, so   *)
(* execution must never leave the account worse than both start and       *)
(* target: that is the safety property checked below.                      *)
(***************************************************************************)
EXTENDS Integers, Sequences, FiniteSets, TLC

CONSTANTS
    FIX,         \* FALSE = code as of 1df3dce; TRUE = proposed ordering + barrier
    SCENARIO,    \* "ANY" (all well-formed start/target pairs) or a named scenario
    PLAN_SKIPS,  \* TRUE = planning may drop legs (no quote / below min_order_value)
    WHEEL        \* "legacy" = USD wheel of 1df3dce (put ITM -> long perp)
                 \* "btc"    = BTC-denominated wheel (call ITM -> short perp = hold USD)

VARIABLES start, target, pos, queue, barrier, fails, stage, log, pending
vars == <<start, target, pos, queue, barrier, fails, stage, log, pending>>

Inst      == {"C1", "H1", "H2", "P1", "P2", "PERP"}
Opts      == Inst \ {"PERP"}
InstOrder == <<"C1", "H1", "H2", "P1", "P2">>      \* plan_rebalance iterates sorted()

Mk(r)     == [i \in Inst |-> IF i \in DOMAIN r THEN r[i] ELSE 0]
Neg(x)    == IF x < 0 THEN -x ELSE 0
Pos(x)    == IF x > 0 THEN x ELSE 0
Max(a, b) == IF a >= b THEN a ELSE b

(* legacy: naked downside / upside as described above.                    *)
(* btc (equity = 1 coin): the wheel's own cover rules, strategy/lots.py    *)
(*   uncovered_put_contracts: short puts beyond USD (= short perp notional)*)
(*   call_cover_capacity_btc: short calls beyond coin (= equity - USD)     *)
Downside(p) ==
    IF WHEEL = "btc"
    THEN Max(Neg(p["P1"]) + Neg(p["P2"]) - Neg(p["PERP"]), 0)
    ELSE Max(Neg(p["P1"]) + Neg(p["P2"]) + Pos(p["PERP"]) - Pos(p["H1"]) - Pos(p["H2"]), 0)
Upside(p) ==
    IF WHEEL = "btc"
    THEN Max(Neg(p["C1"]) - (1 - Neg(p["PERP"])), 0)
    ELSE Max(Neg(p["C1"]) - Pos(p["PERP"]), 0)

(* Same-day transitions that strategy/wheel.py + tail engine really emit.  *)
Named == [
    \* daily take-profit buys back P1, same run sells a fresh put P2
    TP_RESELL    |-> <<Mk([P1 |-> -1, H1 |-> 1]), Mk([P2 |-> -1, H1 |-> 1])>>,
    \* take-profit closes the only short, tail engine releases the hedge
    TP_UNHEDGE   |-> <<Mk([P1 |-> -1, H1 |-> 1]), Mk([PERP |-> 0])>>,
    \* weekly put expired ITM: perp takeover + covered call on the same day
    \* (run_wheel_day: settle -> sync_phase(LONG_PERP) -> _open_new_short_legs)
    TAKEOVER_CC  |-> <<Mk([H1 |-> 1]), Mk([PERP |-> 1, C1 |-> -1, H1 |-> 1])>>,
    \* weekly call expired ITM: close perp, back to CASH, sell a new put
    CALLAWAY_PUT |-> <<Mk([PERP |-> 1, H1 |-> 1]), Mk([P2 |-> -1, H1 |-> 1])>>,
    \* tail roll (DTE < 14): buy H2, sell H1, keep the short put
    HEDGE_ROLL   |-> <<Mk([P1 |-> -1, H1 |-> 1]), Mk([P1 |-> -1, H2 |-> 1])>>,
    \* --- WHEEL = "btc" (working-tree rework) ---
    \* weekly call expired ITM: sell coin at K (short perp = hold USD), then
    \* HOLD_USD sells a USD-covered put on the same day
    BTC_CALLAWAY_PUT |-> <<Mk([PERP |-> 0]), Mk([PERP |-> -1, P2 |-> -1])>>,
    \* weekly put expired ITM: buy coin back (close short perp) -> CASH ->
    \* covered call on the same day
    BTC_PUTBACK_CALL |-> <<Mk([PERP |-> -1]), Mk([C1 |-> -1])>>
]

(* Well-formed portfolios: shorts are short, longs are long, calls covered *)
(* (strategy/wheel.py _call_contracts_within_cover guarantees the target). *)
Dom == { p \in [Inst -> -1..1] :
            /\ \A i \in {"P1", "P2", "C1"} : p[i] <= 0
            /\ \A i \in {"H1", "H2"} : p[i] >= 0
            /\ IF WHEEL = "btc" THEN p["PERP"] <= 0 ELSE p["PERP"] >= 0
            /\ Upside(p) = 0
            /\ (WHEEL = "btc" => Downside(p) = 0) }  \* btc wheel keeps puts USD-covered

Pairs == IF SCENARIO = "ANY"
         THEN { pr \in Dom \X Dom : pr[1] # pr[2] }
         ELSE { Named[SCENARIO] }

(* planner._phase_for: A close short / B buy hedge / C sell long / D new short *)
PhaseOf(i, s, t) ==
    IF i = "PERP"
    THEN IF t[i] * t[i] < s[i] * s[i] THEN "PR" ELSE "PI"   \* |perp| reduce / increase
    ELSE LET buy == t[i] > s[i]
             red == t[i] * t[i] < s[i] * s[i]        \* |target| < |current|
         IN CASE buy /\ red -> "A"
              [] buy        -> "B"
              [] red        -> "C"
              [] OTHER      -> "D"

Changed(s, t) == { i \in Opts : s[i] # t[i] }

(* _apply_hedge_dependency_gate: a required B that did not make it into the *)
(* plan removes every D order from the plan.                               *)
Planned(s, t, dropped) ==
    LET kept == Changed(s, t) \ dropped
    IN IF \E i \in dropped : PhaseOf(i, s, t) = "B"
       THEN { i \in kept : PhaseOf(i, s, t) # "D" }
       ELSE kept

PhaseSeq(set, ph, s, t) == SelectSeq(InstOrder, LAMBDA i : i \in set /\ PhaseOf(i, s, t) = ph)
PerpSeq(ph, s, t) == IF s["PERP"] # t["PERP"] /\ PhaseOf("PERP", s, t) = ph
                     THEN <<"PERP">> ELSE <<>>

BuildQueue(set, s, t) ==
    IF FIX
    THEN \* proposed: risk-reducing steps first, perp in the middle
         PhaseSeq(set, "A", s, t) \o PerpSeq("PR", s, t) \o PhaseSeq(set, "B", s, t)
           \o PerpSeq("PI", s, t) \o PhaseSeq(set, "C", s, t) \o PhaseSeq(set, "D", s, t)
    ELSE \* current: options A,B,C,D; perp is a separate stage afterwards
         PhaseSeq(set, "A", s, t) \o PhaseSeq(set, "B", s, t)
           \o PhaseSeq(set, "C", s, t) \o PhaseSeq(set, "D", s, t)

Drops == IF PLAN_SKIPS THEN SUBSET Opts ELSE {{}}

Init ==
    \E pr \in Pairs, d \in Drops :
        LET s == pr[1]
            t == pr[2]
        IN /\ start = s
           /\ target = t
           /\ pos = s
           /\ queue = BuildQueue(Planned(s, t, d \cap Changed(s, t)), s, t)
           \* FIX: a risk-reducing leg (A/B) that never made it into the plan
           \* closes the barrier up front, exactly like a failed one.
           /\ barrier = IF FIX
                         THEN ~\E i \in d \cap Changed(s, t) : PhaseOf(i, s, t) \in {"A", "B"}
                         ELSE TRUE
           /\ fails = 0
           \* P3-2: check both order books before the first leg or hook.
           /\ pending \in IF FIX THEN {"none", "option", "perp"} ELSE {"none"}
           /\ stage = IF pending = "none" THEN "run" ELSE "refused"
           /\ log = <<>>

Reduces(ph) == ph \in {"A", "C", "PR"}           \* reduce_only legs
(* current: only C/D wait on the barrier; only B pulls it down.            *)
(* FIX: once a risk-reducing step (A/PR/B/PI) failed or was dropped, only  *)
(* further short buy-backs (A) may run. PR must wait too: selling the perp *)
(* while a covered call could not be bought back leaves the call naked.   *)
Blocked(ph) == ~barrier /\ (IF FIX THEN ph \in {"PR", "PI", "C", "D"} ELSE ph \in {"C", "D"})
Trips(ph)   == IF FIX THEN ph \in {"A", "PR", "B", "PI"} ELSE ph = "B"

(* Per-leg outcomes (see OrderLifecycle.tla for how each one arises):      *)
(*   filled            FILLED                                              *)
(*   skipped           SKIPPED: timeout/transient, nothing landed          *)
(*   landed_unrecorded SKIPPED, but the order did fill on the exchange     *)
(*   hardfail          RuntimeError -> FAILED (reduce_only) / ABORTED      *)
Outcomes == {"filled", "skipped", "landed_unrecorded", "hardfail"}

Step ==
    /\ stage = "run"
    /\ queue # <<>>
    /\ LET i  == Head(queue)
           ph == PhaseOf(i, start, target)
       IN IF Blocked(ph)
          THEN /\ queue' = Tail(queue)
               /\ fails' = fails + 1
               /\ log' = Append(log, <<i, ph, "blocked">>)
               /\ UNCHANGED <<pos, barrier, stage, start, target>>
          ELSE \E out \in Outcomes :
               /\ pos' = IF out \in {"filled", "landed_unrecorded"}
                         THEN [pos EXCEPT ![i] = target[i]] ELSE pos
               /\ fails' = IF out = "filled" THEN fails ELSE fails + 1
               /\ barrier' = (barrier /\ (out = "filled" \/ ~Trips(ph)))
               /\ queue' = IF out = "hardfail" /\ ~Reduces(ph) THEN <<>> ELSE Tail(queue)
               /\ log' = Append(log, <<i, ph, out>>)
               /\ UNCHANGED <<stage, start, target>>

(* run_trade/executor.py: perp runs only if option_result.executed.       *)
OptionsDone ==
    /\ stage = "run"
    /\ queue = <<>>
    /\ IF FIX
       THEN stage' = "done"
       ELSE LET executed == fails = 0 /\ \A i \in Opts : pos[i] = target[i]
            IN stage' = IF executed /\ start["PERP"] # target["PERP"] THEN "perp" ELSE "done"
    /\ UNCHANGED <<start, target, pos, queue, barrier, fails, log>>

PerpStep ==
    /\ stage = "perp"
    /\ \E out \in {"filled", "failed"} :
         /\ pos' = IF out = "filled" THEN [pos EXCEPT !["PERP"] = target["PERP"]] ELSE pos
         /\ log' = Append(log, <<"PERP", PhaseOf("PERP", start, target), out>>)
    /\ stage' = "done"
    /\ UNCHANGED <<start, target, queue, barrier, fails>>

Done == stage \in {"done", "refused"} /\ UNCHANGED vars

Next == UNCHANGED pending /\ (Step \/ OptionsDone \/ PerpStep \/ Done)
Spec == Init /\ [][Next]_vars

-----------------------------------------------------------------------------
TypeOK ==
    /\ pos \in [Inst -> -1..1]
    /\ stage \in {"run", "perp", "done", "refused"}
    /\ barrier \in BOOLEAN

NoSubmitWithPending == pending # "none" => (stage = "refused" /\ pos = start /\ log = <<>>)

Bounded(p) ==
    /\ Downside(p) <= Max(Downside(start), Downside(target))
    /\ Upside(p)   <= Max(Upside(start), Upside(target))

(* S1: after the round (the state the account sits in until the next run) *)
AtRestRiskBounded == stage = "done" => Bounded(pos)

(* S2: also between legs (seconds to minutes inside one round)            *)
TransientRiskBounded == Bounded(pos)

(* S3: the fix must not break the happy path: all filled => target reached *)
HappyPathReachesTarget ==
    (/\ stage = "done"
     /\ ~PLAN_SKIPS
     /\ \A k \in 1..Len(log) : log[k][3] = "filled")
    => pos = target
=============================================================================
