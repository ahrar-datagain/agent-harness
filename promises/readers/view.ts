const words: Record<string, string> = {
  decision: "Only the reader or the replacement given their points can lift a refusal.",
  safe: "Every no needs a later yes for the whole repair.",
  canEnd: "The reader can name just this commit.",
  arrival: "Only the time spoken counts.",
  unrelated: "Other work changes nothing.",
  withoutReader: "Ignoring who spoke lets a stranger lift a refusal.",
}

export const title = { lemmas: "When a reader says no", proof: "How the rule holds" }
export const lemma = ({ shortName }: { shortName: string }) => words[shortName]

const steps: Record<string, string> = {
  "root.0": "The reader had authority at the time. Every named change is present.",
  "root.1": "One later yes naming just this commit can lift the refusal.",
  "root.2": "Reordering delivery leaves the decision unchanged.",
  "root.3": "An unrelated commit cannot change the answer.",
}
export const branch = ({ id, goal }: { id: string, goal: string }) =>
  id === "root" ? words[goal.includes("Safe") ? "decision" : "withoutReader"] : steps[id]
export const caseLabel = (tag: string) =>
  ({ refine_1: "Who", refine_2: "How", refine_3: "When", refine_4: "What" } as Record<string, string>)[tag]
