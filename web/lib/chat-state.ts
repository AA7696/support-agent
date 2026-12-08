// The chat widget's state machine (Step 7.1), apart from React so it reads as one place:
// every server event and user action is an `Action`, and `chatReducer` says what the
// widget shows next.
//
//   idle → sending → queued → working ("Checking your payments…") → idle (answered)
//                                                                 ↘ waiting (approval)
//                                                                 ↘ with_person (handed over)
//
// A staff member can take over at any point (Step 7.3): their `message` events (a system
// line, then their replies) carry the conversation's status, which sets the phase.
//
// A new EventSource replays the conversation's kept events from the start, so old runs
// pass through quickly on a reload: replies already shown are skipped by message id.

export type Sender = "customer" | "ai" | "staff" | "system";
export type ChatMessage = {
  id: string;
  sender: Sender;
  content: string;
  author?: string | null; // a staff reply's writer, first name only
  pending?: boolean;
};

export type Phase =
  | "loading" // reading a saved conversation
  | "idle" // ready for a message
  | "sending" // the message is on its way to us
  | "queued" // saved; waiting for a worker to pick it up
  | "working" // the agents are on it
  | "waiting" // part of it needs a colleague's approval
  | "with_person" // handed over to a person
  | "error";

export type ChatState = {
  phase: Phase;
  messages: ChatMessage[];
  progress: string[]; // what the agents have done in the current run
  error: string | null;
};

export const initialState: ChatState = { phase: "loading", messages: [], progress: [], error: null };

export type RunStatus =
  | "started"
  | "answered"
  | "handed_over"
  | "waiting_approval"
  | "will_retry"
  | "failed"
  | "withheld"; // finished after a staff member took over: they answer instead

export type Action =
  | { type: "loaded"; messages: ChatMessage[]; status: string | null }
  | { type: "sending"; message: ChatMessage }
  | { type: "accepted"; localId: string; messageId: string; queued: boolean }
  | { type: "send_failed"; localId: string; error: string }
  | { type: "run"; status: RunStatus }
  | { type: "progress"; text: string }
  | { type: "reply"; messageId: string; content: string }
  | { type: "message"; message: ChatMessage; status: string }
  | { type: "stream_lost" };

const WITH_PERSON = "A colleague is looking after this conversation and will reply here.";

function withMessage(messages: ChatMessage[], message: ChatMessage): ChatMessage[] {
  return messages.some((m) => m.id === message.id) ? messages : [...messages, message];
}

export function chatReducer(state: ChatState, action: Action): ChatState {
  switch (action.type) {
    case "loaded": {
      const phase =
        action.status === "human_handling"
          ? "with_person"
          : action.status === "needs_approval"
            ? "waiting"
            : "idle";
      return { ...state, phase, messages: action.messages, progress: [], error: null };
    }
    case "sending":
      return { ...state, phase: "sending", messages: [...state.messages, action.message], error: null };
    case "accepted":
      return {
        ...state,
        // No run queued: a person is handling the conversation (or must approve something).
        phase: action.queued ? "queued" : "with_person",
        progress: [],
        error: action.queued ? null : WITH_PERSON,
        messages: state.messages.map((m) =>
          m.id === action.localId ? { ...m, id: action.messageId, pending: false } : m,
        ),
      };
    case "send_failed":
      return {
        ...state,
        phase: "error",
        error: action.error,
        messages: state.messages.filter((m) => m.id !== action.localId),
      };
    case "run":
      switch (action.status) {
        case "started":
          return { ...state, phase: "working", progress: [], error: null };
        case "answered":
          return { ...state, phase: "idle", progress: [] };
        case "waiting_approval":
          return { ...state, phase: "waiting", progress: [] };
        case "handed_over":
          return { ...state, phase: "with_person", progress: [] };
        case "will_retry":
          return { ...state, phase: "queued", progress: [...state.progress, "Something went wrong, trying again…"] };
        case "failed":
          return { ...state, phase: "with_person", progress: [], error: WITH_PERSON };
        case "withheld":
          return { ...state, phase: "with_person", progress: [] };
      }
      return state;
    case "progress":
      if (state.progress.includes(action.text)) return state; // said already in this run
      return { ...state, phase: "working", progress: [...state.progress, action.text] };
    case "reply":
      return {
        ...state,
        messages: withMessage(state.messages, { id: action.messageId, sender: "ai", content: action.content }),
      };
    case "message": {
      // A staff reply or a system line. Who answers next follows the conversation's status;
      // a run still on its way (queued, working) keeps its phase until it reports back.
      const messages = withMessage(state.messages, action.message);
      const busy = state.phase === "sending" || state.phase === "queued" || state.phase === "working";
      if (action.status === "human_handling") {
        return { ...state, messages, phase: "with_person", progress: [], error: null };
      }
      if (action.status === "ai_handling" || action.status === "resolved") {
        return { ...state, messages, phase: busy ? state.phase : "idle", error: null };
      }
      return { ...state, messages };
    }
    case "stream_lost":
      return state.phase === "working" || state.phase === "queued"
        ? { ...state, progress: [...state.progress, "Reconnecting…"] }
        : state;
  }
}

/** Whether the customer can type a new message now. */
export function canSend(phase: Phase): boolean {
  return phase !== "loading" && phase !== "sending" && phase !== "queued" && phase !== "working";
}
