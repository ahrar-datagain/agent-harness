import Lean.Data.Json

namespace Readers

/-- One word, after resolving commit ranges and identical changes. Zero means an
    unknown reader or unnamed piece. Times are ranks of instants, preserving ties. -/
structure Word where
  id : Nat
  reader : Nat
  time : Nat
  piece : Nat
  yes : Bool
  asked : Bool
  names : List Nat
  above : List Nat
  points : List (Nat × Nat)
  deriving Lean.FromJson

/-- Each handover records the refusal and the time of the appointed reader’s GO. -/
def ends (version : List Nat) (c : Nat) (n a : Word) : Bool :=
  a.yes && n.time < a.time && a.reader != 0 && a.names.all version.contains &&
    (a.reader == n.reader || a.points.any (fun (id, t) => id == n.id && t ≤ a.time)) &&
    (a.names.contains c || (n.piece != 0 && a.piece == n.piece && a.above.contains c))

def refuses (c : Nat) (n : Word) : Bool := !n.yes && n.names.contains c

/-- A release also needs a qualifying yes from a reader the harness asked. -/
def accepts (version : List Nat) (c : Nat) (release : Bool) (ws : List Word) : Bool :=
  let nos := ws.filter (refuses c)
  nos.all (fun n => ws.any (ends version c n)) &&
    ws.any fun a => a.yes && (!release || a.asked) &&
      (a.names.contains c || nos.any fun n => ends version c n a)

variable {version : List Nat} {c : Nat} {ws vs : List Word} {n : Word} {release : Bool}

/-- Each refusal has a later yes from its reader or the person given those points. -/
def Safe (version : List Nat) (c : Nat) (release : Bool) (ws : List Word) : Prop :=
  accepts version c release ws → ∀ n ∈ ws, n.yes = false → c ∈ n.names →
    ∃ a ∈ ws, a.yes = true ∧ n.time < a.time ∧ a.reader ≠ 0 ∧ (∀ k ∈ a.names, k ∈ version) ∧
      (a.reader = n.reader ∨ ∃ id t, (id, t) ∈ a.points ∧ id = n.id ∧ t ≤ a.time) ∧
      (c ∈ a.names ∨ (n.piece ≠ 0 ∧ a.piece = n.piece ∧ c ∈ a.above))

/-- A refusal cannot be overlooked. -/
theorem safe : Safe version c release ws := by
  intro h n mem no about
  simp only [accepts, Bool.and_eq_true, List.all_eq_true] at h
  have found := h.1 n (by simp [refuses, mem, no, about])
  simpa [ends, List.any_eq_true, List.all_eq_true, and_assoc] using found

/-- Naming just this commit suffices. A lost identity needs a recorded handover. -/
theorem canEnd (here : c ∈ version) (n : Word) :
    ∃ a, a.names = [c] ∧ ends version c n a = true ∧ accepts version c release [n, a] = true := by
  by_cases unknown : n.reader = 0
  · refine ⟨⟨n.id + 1, 1, n.time + 1, n.piece, true, true, [c], [], [(n.id, n.time + 1)]⟩, rfl, ?_⟩
    simp [accepts, refuses, ends, here]
  · refine ⟨⟨n.id + 1, n.reader, n.time + 1, n.piece, true, true, [c], [], []⟩, rfl, ?_⟩
    simp [accepts, refuses, ends, here, unknown]

/-- Only the time spoken matters. Reordering delivery leaves the decision unchanged. -/
theorem arrival (p : ws.Perm vs) : accepts version c release ws = accepts version c release vs := by
  apply Bool.eq_iff_iff.mpr
  simp only [accepts, Bool.and_eq_true, Bool.or_eq_true, List.any_eq_true,
    List.all_eq_true, List.mem_filter, p.mem_iff]

/-- A word about another commit that does not repair this one changes nothing. -/
theorem unrelated (direct : c ∉ n.names) (repair : c ∉ n.above) :
    accepts version c release (n :: ws) = accepts version c release ws := by
  have other (w : Word) : ends version c w n = false := by simp [ends, direct, repair]
  have none : (ws.any fun _ => false) = false := by simp [List.any_eq_false]
  simp [accepts, refuses, direct, other, none]

/-- A no stays until the right reader answers it. -/
theorem decision (version : List Nat) (c : Nat) (release : Bool) (ws : List Word) :
    Safe version c release ws ∧
    (c ∈ version → ∀ n, ∃ a, a.names = [c] ∧ ends version c n a = true ∧
      accepts version c release [n, a] = true) ∧
    (∀ vs, ws.Perm vs → accepts version c release ws = accepts version c release vs) ∧
    (∀ n, c ∉ n.names → c ∉ n.above → accepts version c release (n :: ws) = accepts version c release ws) := by
  refine ⟨?_, ?_, ?_, ?_⟩
  · exact safe
  · exact canEnd
  · exact fun _ p => arrival p
  · exact fun _ d r => unrelated d r

/-- Forgetting whose no it was would let an unrelated reader clear it. -/
theorem withoutReader :
    ∃ n a : Word, refuses 1 n = true ∧ a.reader ≠ n.reader ∧ a.points = [] ∧
      ends [1] 1 { n with reader := a.reader } a = true ∧ accepts [1] 1 true [n, a] = false := by
  exact ⟨⟨1, 1, 1, 1, false, true, [1], [], []⟩,
    ⟨2, 2, 2, 1, true, true, [1], [], []⟩, by decide⟩

end Readers

open Readers Lean

structure History where
  version : List Nat
  commit : Nat
  words : List Word
  deriving FromJson

def main : IO Unit := do
  let input ← IO.getStdin
  repeat
    let line ← input.getLine
    if line.isEmpty then break
    let h : History ← IO.ofExcept (Json.parse line >>= fromJson?)
    let result := accepts h.version h.commit
    IO.println s!"{result false h.words} {result true h.words}"
