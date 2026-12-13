import 'package:flutter/material.dart';

import 'factory_client.dart';

/// A read-only preview: no transport, authorization or destination inference.
class AttentionSection extends StatelessWidget {
  const AttentionSection({
    super.key,
    required this.preview,
    required this.fresh,
    required this.onOpen,
    this.emptyLabel = 'No Director action reported.',
  });

  final AttentionPreview preview;
  final bool fresh;
  final ValueChanged<AttentionReason> onOpen;
  final String emptyLabel;

  @override
  Widget build(BuildContext context) {
    final theme = Theme.of(context);
    final colors = theme.colorScheme;
    final secondary = theme.textTheme.bodyMedium?.copyWith(
      color: colors.onSurfaceVariant,
    );
    return Padding(
      padding: const EdgeInsets.only(top: 16, bottom: 4),
      child: Semantics(
        container: true,
        explicitChildNodes: true,
        child: Column(
          crossAxisAlignment: CrossAxisAlignment.stretch,
          children: [
            Semantics(
              container: true,
              header: true,
              child: Text(
                'Why it needs you',
                style: theme.textTheme.labelMedium,
              ),
            ),
            const SizedBox(height: 4),
            if (!fresh)
              Text('Reasons unknown · observation is stale.', style: secondary)
            else ...[
              if (!preview.complete)
                Text(
                  preview.rows.isEmpty
                      ? 'Reasons unknown · observation is incomplete.'
                      : 'Other reasons unknown · observation is incomplete.',
                  style: secondary,
                ),
              if (preview.contextNote case final note?)
                Text(note, style: secondary),
              if (preview.complete &&
                  preview.rows.isEmpty &&
                  preview.contextNote == null)
                Text(emptyLabel, style: secondary),
              for (final (index, reason) in preview.rows.indexed) ...[
                if (index > 0) const Divider(height: 1),
                TextButton(
                  onPressed: () => onOpen(reason),
                  style: TextButton.styleFrom(
                    minimumSize: const Size(48, 48),
                    padding: const EdgeInsets.symmetric(
                      vertical: 8,
                      horizontal: 4,
                    ),
                    alignment: AlignmentDirectional.centerStart,
                  ),
                  child: Semantics(
                    hint: reason.workItemId == null
                        ? 'Show team context'
                        : 'Open work item details',
                    child: Row(
                      children: [
                        Expanded(
                          child: Text(
                            reason.label,
                            style: theme.textTheme.bodyMedium?.copyWith(
                              color: colors.onSurface,
                            ),
                          ),
                        ),
                        const SizedBox(width: 8),
                        const Icon(Icons.chevron_right, size: 20),
                      ],
                    ),
                  ),
                ),
              ],
            ],
          ],
        ),
      ),
    );
  }
}
