import 'package:flutter/material.dart';

import 'factory_client.dart';
import 'overview_controller.dart';

class CampaignHeadline extends StatelessWidget {
  const CampaignHeadline({
    super.key,
    required this.progress,
    this.team,
    this.stale = false,
  });

  final TeamCampaignProgress? progress;
  final String? team;
  final bool stale;

  @override
  Widget build(BuildContext context) {
    final type = Theme.of(context).textTheme;
    final done = progress?.done;
    final scope = progress?.inScope;
    final closed = progress?.closed;
    return Padding(
      padding: const EdgeInsets.symmetric(vertical: 12),
      child: Column(
        crossAxisAlignment: CrossAxisAlignment.start,
        children: [
          Semantics(
            header: true,
            child: Text(
              team == null ? 'Active campaign' : 'Active campaign · $team',
              style: type.titleMedium,
            ),
          ),
          const SizedBox(height: 4),
          if (done == null)
            const Text('Campaign progress unavailable')
          else ...[
            Text(
              scope == null ? '$done done' : '$done of $scope done',
              style: type.titleLarge,
            ),
            if (scope == null) const Text('scope unknown'),
          ],
          if (closed != null && closed > 0) Text('$closed closed without delivery'),
          if (stale) const Text('Campaign progress is stale · refresh failed'),
          if (progress?.stale == true) const Text('Backlog observation is stale'),
        ],
      ),
    );
  }
}

class OverviewCampaignCard extends StatelessWidget {
  const OverviewCampaignCard({
    super.key,
    required this.headline,
    required this.onOpen,
    required this.stale,
  });

  final TeamHeadline headline;
  final VoidCallback? onOpen;
  final bool stale;

  @override
  Widget build(BuildContext context) {
    final theme = Theme.of(context);
    final progress = headline.progress;
    final done = progress?.done;
    final scope = progress?.inScope;
    final closed = progress?.closed;
    final count = done == null
        ? 'Campaign progress unavailable'
        : scope == null ? '$done done' : '$done of $scope done';
    final fraction = done != null && scope != null && scope > 0
        ? (done / scope).clamp(0.0, 1.0)
        : null;
    final notes = [
      if (progress != null && scope == null) 'scope unknown',
      if (closed != null && closed > 0) '$closed closed without delivery',
      if (stale && progress != null) 'Campaign progress is stale · refresh failed',
      if (progress?.stale == true) 'Backlog observation is stale',
    ];
    final open = headline.campaignId == null ? null : onOpen;
    return Semantics(
      container: true,
      excludeSemantics: true,
      button: open != null,
      onTap: open,
      label: [headline.selector, headline.team, count, ...notes].join(', '),
      value: fraction == null ? null : '${(fraction * 100).round()}%',
      child: Card(
        clipBehavior: Clip.antiAlias,
        child: InkWell(
          onTap: open,
          child: ConstrainedBox(
            constraints: const BoxConstraints(minHeight: 48, minWidth: 48),
            child: Padding(
              padding: const EdgeInsets.all(16),
              child: Column(
                crossAxisAlignment: CrossAxisAlignment.stretch,
                children: [
                  Row(children: [
                    Expanded(child: Text(headline.selector, style: theme.textTheme.titleMedium)),
                    if (open != null) const Icon(Icons.chevron_right),
                  ]),
                  Text(headline.team, style: theme.textTheme.bodyMedium),
                  const SizedBox(height: 8),
                  Text(count, style: theme.textTheme.titleMedium),
                  if (fraction != null)
                    Padding(
                      padding: const EdgeInsets.symmetric(vertical: 8),
                      child: LinearProgressIndicator(
                        value: fraction,
                        color: theme.colorScheme.tertiary,
                        backgroundColor: theme.colorScheme.surfaceContainerHighest,
                      ),
                    ),
                  for (final note in notes) Text(note),
                ],
              ),
            ),
          ),
        ),
      ),
    );
  }
}
