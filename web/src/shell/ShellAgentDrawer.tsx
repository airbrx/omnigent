import { useSession } from "@/hooks/useSession";
import { writeLastAgentId } from "@/lib/agentPreferences";
import { useNavigate, useParams, useSearchParams } from "@/lib/routing";
import { AgentDrawer } from "./AgentDrawer";

/** Agents that start through their own workspace landing instead of the composer. */
const WORKSPACE_AGENT_NAMES = new Set(["iris", "eva", "tally"]);

interface ShellAgentDrawerProps {
  open: boolean;
  onClose: () => void;
}

/**
 * The sidebar's agent roster, mounted once by the app shell.
 *
 * A composer pick lands on `/?agent=<id>` (keeping a scoped `project`), not a
 * bare `/`: "/" and "/c/:id" share a page, so only the query param makes the
 * mounted landing apply the new agent over its remembered one.
 */
export function ShellAgentDrawer({ open, onClose }: ShellAgentDrawerProps) {
  const navigate = useNavigate();
  const [searchParams] = useSearchParams();
  const { conversationId } = useParams<{ conversationId: string }>();
  const { session } = useSession(conversationId);
  const inSession = conversationId !== undefined && session?.id === conversationId;

  return (
    <AgentDrawer
      open={open}
      onClose={onClose}
      onOpenWorkspace={(agentName) => {
        onClose();
        navigate(
          inSession && session?.agentName === agentName
            ? `/${agentName}/${conversationId}`
            : `/${agentName}`,
        );
      }}
      onSelectAgent={(agent) => {
        onClose();
        // The landing creates the session on the host the agent's binding names.
        if (WORKSPACE_AGENT_NAMES.has(agent.name)) {
          navigate(`/${agent.name}?mode=chat`);
          return;
        }
        writeLastAgentId(agent.id);
        const target = new URLSearchParams();
        const project = searchParams.get("project");
        if (project) target.set("project", project);
        target.set("agent", agent.id);
        navigate(`/?${target.toString()}`);
      }}
    />
  );
}
