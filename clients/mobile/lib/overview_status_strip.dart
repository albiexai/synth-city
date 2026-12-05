import 'package:flutter/material.dart';

import 'factory_client.dart';
import 'relative_time.dart';

class OverviewStatusStrip extends StatelessWidget {
  const OverviewStatusStrip({
    super.key,
    required this.observation,
    required this.lastRead,
    required this.now,
    required this.fresh,
  });

  final Overview observation;
  final DateTime lastRead;
  final DateTime now;
  final bool fresh;

  @override
  Widget build(BuildContext context) {
    final runtime = observation.automation;
    final theme = Theme.of(context);
    final eligible = switch (runtime.eligible) {
      final count? => '$count eligible',
      null => 'eligibility unknown',
    };
    final configured = switch (runtime.configured) {
      final count? => '$count configured',
      null => 'configured count unknown',
    };
    return Semantics(
      container: true,
      explicitChildNodes: true,
      child: Padding(
        padding: const EdgeInsets.only(bottom: 12),
        child: Column(
          crossAxisAlignment: CrossAxisAlignment.start,
          children: [
            Wrap(
              spacing: 12,
              crossAxisAlignment: WrapCrossAlignment.center,
              children: [
                RelativeTimeLabel.observed(
                  time: observation.generatedAt,
                  now: now,
                ),
                Semantics(
                  container: true,
                  child: Text(
                    fresh ? 'Live' : 'Stale',
                    style: theme.textTheme.labelLarge,
                  ),
                ),
                if (!fresh) RelativeTimeLabel.read(time: lastRead, now: now),
              ],
            ),
            Semantics(
              container: true,
              child: Text(
                'Scheduler ${runtime.scheduler.name}${switch (runtime.mode) {
                  AutomationMode.recoveryOnly => ' · Recovery only',
                  AutomationMode.unknown => ' · Mode unknown',
                  AutomationMode.normal => '',
                }}',
                style: theme.textTheme.bodyMedium,
              ),
            ),
            Semantics(
              container: true,
              child: Text(
                'Repository intake: $eligible · $configured',
                style: theme.textTheme.bodyMedium,
              ),
            ),
          ],
        ),
      ),
    );
  }
}
