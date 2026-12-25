/**
 * Compile-time contract check (spec §12): the hand-written types the pages use must be satisfied by
 * what the server actually returns, as described by its OpenAPI document (docs/openapi.json, generated
 * into schema.gen.ts by `npm run gen:api`). If the backend renames or drops a field, `tsc` fails here.
 */
import type { components } from "./schema.gen";
import type { Agent, Approval, Artifact, Brainstorm, BrainstormSetup, Conversation, ConversationMessage, Deliverables, Finding, Idea, IncubatedProject, Project, Review, ReviewChanges, Run, Task, TaskEvent } from "./types";

type S = components["schemas"];
// Fields with a server-side default are optional in the schema but always present in a response.
type Present<T> = { [K in keyof T]-?: Exclude<T[K], undefined> };
type Satisfies<Server, Client> = [Present<Server>] extends [Client] ? true : false;
type Assert<T extends true> = T;

export type ContractChecks = [
  Assert<Satisfies<S["ProjectOut"], Project>>,
  Assert<Satisfies<S["TaskOut"], Task>>,
  Assert<Satisfies<S["AgentOut"], Agent>>,
  Assert<Satisfies<S["RunOut"], Run>>,
  Assert<Satisfies<S["ArtifactOut"], Artifact>>,
  Assert<Satisfies<S["FindingOut"], Finding>>,
  Assert<Satisfies<S["ReviewOut"], Review>>,
  Assert<Satisfies<S["ReviewChangesOut"], ReviewChanges>>,
  Assert<Satisfies<S["ApprovalOut"], Approval>>,
  Assert<Satisfies<S["EventOut"], TaskEvent>>,
  Assert<Satisfies<S["DeliverablesOut"], Deliverables>>,
  Assert<Satisfies<S["ConversationOut"], Conversation>>,
  Assert<Satisfies<S["ConversationMessageOut"], ConversationMessage>>,
  Assert<Satisfies<S["BrainstormOut"], Brainstorm>>,
  Assert<Satisfies<S["BrainstormSetupOut"], BrainstormSetup>>,
  Assert<Satisfies<S["IncubatedProject"], IncubatedProject>>,
  Assert<Satisfies<S["IdeaOut"], Idea>>,
];
