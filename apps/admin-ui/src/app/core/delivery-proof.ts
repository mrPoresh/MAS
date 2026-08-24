import { AdminConversationMessage, AdminRunSummary } from './api.models';

/**
 * Raw outbound rows are not display authority. Only the exact message named by
 * a completed receipt-backed delivery projection may appear as a sent reply.
 */
export function messageIsDisplayable(
  message: AdminConversationMessage,
  runs: readonly AdminRunSummary[],
): boolean {
  if (message.direction !== 'outbound') {
    return true;
  }

  return runs.some((run) => {
    const delivery = run.delivery;
    return (
      delivery.status === 'delivered' &&
      delivery.child_run_id !== null &&
      delivery.receipt_id !== null &&
      delivery.message_id === message.message_id &&
      delivery.message_sequence === message.sequence &&
      delivery.text === message.text &&
      delivery.language === message.language &&
      delivery.delivered_at === message.created_at
    );
  });
}
