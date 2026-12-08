------------------------------ MODULE AtomicSave ------------------------------
(***************************************************************************)
(* io_durability.atomic_replace + load_with_bak under crashes.             *)
(*                                                                         *)
(*   1 write tmp            (page cache only)                              *)
(*   2 fsync(tmp)                                                          *)
(*   3 copy2(main -> .bak)  (never fsynced)                                *)
(*   4 rename(tmp -> main)                                                 *)
(*   5 fsync(dir)                                                          *)
(*   load: main valid ? main : (.bak valid ? .bak : None)                  *)
(*                                                                         *)
(* For every name we track Cand[n] = the set of contents that name can     *)
(* have after a power loss at this instant. GARBAGE = torn / zero-filled   *)
(* data, NONE = file absent; both make the reader return None.             *)
(*                                                                         *)
(* FULL_FSYNC = TRUE models Linux fsync / macOS fcntl(F_FULLFSYNC).        *)
(* FULL_FSYNC = FALSE models plain os.fsync on macOS, which per fsync(2)   *)
(* only hands data to the drive; the drive may still lose or reorder it.   *)
(* FLUSH lets the OS / drive write everything back now and then.           *)
(***************************************************************************)
EXTENDS Integers, TLC

CONSTANTS FULL_FSYNC, MaxVer

NONE    == 0
GARBAGE == -1
Valid(c) == c >= 1

VARIABLES
    vol,      \* [main, bak, tmp] -> visible content
    cand,     \* [main, bak, tmp] -> set of possible contents after power loss
    tmpInode, \* candidates of the inode being renamed (carried by rename)
    pc,       \* idle | wrote | synced | copied | renamed
    acked,    \* last version whose save() returned
    loaded    \* result of the most recent post-crash load (-2 = none yet)
vars == <<vol, cand, tmpInode, pc, acked, loaded>>

Names == {"main", "bak", "tmp"}

Init ==
    /\ vol = [n \in Names |-> NONE]
    /\ cand = [n \in Names |-> {NONE}]
    /\ tmpInode = {NONE}
    /\ pc = "idle"
    /\ acked = 0
    /\ loaded = -2

WriteTmp ==
    /\ pc = "idle" /\ acked < MaxVer
    /\ vol' = [vol EXCEPT !["tmp"] = acked + 1]
    /\ cand' = [cand EXCEPT !["tmp"] = @ \cup {acked + 1, GARBAGE}]
    /\ pc' = "wrote"
    /\ UNCHANGED <<tmpInode, acked, loaded>>

FsyncTmp ==
    /\ pc = "wrote"
    /\ cand' = IF FULL_FSYNC THEN [cand EXCEPT !["tmp"] = {vol["tmp"]}] ELSE cand
    /\ pc' = "synced"
    /\ UNCHANGED <<vol, tmpInode, acked, loaded>>

CopyBak ==                             \* shutil.copy2, no fsync
    /\ pc = "synced"
    /\ vol' = [vol EXCEPT !["bak"] = vol["main"]]
    /\ cand' = [cand EXCEPT !["bak"] = @ \cup {vol["main"], GARBAGE}]
    /\ pc' = "copied"
    /\ UNCHANGED <<tmpInode, acked, loaded>>

Rename ==                              \* main may still resolve to the old inode
    /\ pc = "copied"
    /\ vol' = [vol EXCEPT !["main"] = vol["tmp"], !["tmp"] = NONE]
    /\ tmpInode' = cand["tmp"]
    /\ cand' = [cand EXCEPT !["main"] = @ \cup cand["tmp"], !["tmp"] = {NONE}]
    /\ pc' = "renamed"
    /\ UNCHANGED <<acked, loaded>>

FsyncDir ==
    /\ pc = "renamed"
    /\ cand' = IF FULL_FSYNC THEN [cand EXCEPT !["main"] = tmpInode] ELSE cand
    /\ acked' = vol["main"]            \* save() returns
    /\ pc' = "idle"
    /\ UNCHANGED <<vol, tmpInode, loaded>>

Flush ==                               \* periodic writeback catches up
    /\ cand' = [n \in Names |-> {vol[n]}]
    /\ tmpInode' = IF pc = "renamed" THEN {vol["main"]} ELSE {vol["tmp"]}
    /\ UNCHANGED <<vol, pc, acked, loaded>>

Load(m, b) == IF Valid(m) THEN m ELSE IF Valid(b) THEN b ELSE NONE

PowerLoss ==
    /\ \E m \in cand["main"], b \in cand["bak"] :
         /\ loaded' = Load(m, b)
         /\ vol' = [main |-> m, bak |-> b, tmp |-> NONE]
         /\ cand' = [main |-> {m}, bak |-> {b}, tmp |-> {NONE}]
    /\ tmpInode' = {NONE}
    /\ pc' = "idle"
    \* the process restarts; the next save is acked+1 again
    /\ acked' = IF Valid(loaded') THEN loaded' ELSE 0


Next == WriteTmp \/ FsyncTmp \/ CopyBak \/ Rename \/ FsyncDir \/ Flush \/ PowerLoss
Spec == Init /\ [][Next]_vars

-----------------------------------------------------------------------------
(* Checked on the PowerLoss step itself (an action property), against the *)
(* acked version just before the crash.                                    *)
(* D1: once a save returned, a crash never makes the state unreadable.     *)
NeverLost   == [][PowerLoss /\ acked >= 1 => loaded' # NONE]_vars
(* D2: once save(v) returned, a crash never rolls back to an older version.*)
NoRollback  == [][PowerLoss => loaded' = NONE \/ loaded' >= acked]_vars
=============================================================================
