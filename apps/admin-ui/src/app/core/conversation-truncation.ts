import { AdminConversationDetail } from './api.models';

const TRACE_SECTION_LIMIT = 50;

export function conversationTraceTruncationNotice(
  detail: AdminConversationDetail | null,
): string {
  if (!detail) return '';
  const sections = [
    detail.messages_has_more ? 'messages' : null,
    detail.turns_has_more ? 'turns' : null,
    detail.runs_has_more ? 'runs' : null,
  ].filter((section): section is string => section !== null);
  if (!sections.length) return '';
  return `Trace truncated: additional ${sections.join(', ')} exist beyond the ${TRACE_SECTION_LIMIT}-item per-section safety cap.`;
}
