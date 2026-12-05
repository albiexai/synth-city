import 'package:flutter/material.dart';

import 'factory_client.dart';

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
