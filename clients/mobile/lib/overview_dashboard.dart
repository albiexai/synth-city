import 'package:flutter/material.dart';

import 'blue_hour.dart';
import 'campaign_headline.dart';
import 'overview_controller.dart';
import 'read_components.dart';
import 'read_scaffold.dart' show ReadRefreshIndicator, localStamp;
import 'relative_time.dart';
import 'visible_refresh.dart';
import 'work_screens.dart' show workCategoryLabels;

/// The navigation shell owns the branded app bar and visible-route scheduler.
class OverviewDashboard extends StatelessWidget {
  const OverviewDashboard({
    super.key,
    required this.controller,
    required this.openWork,
    required this.changeController,
  });

  final OverviewController controller;
  final ValueChanged<String> openWork;
  final VoidCallback changeController;

  @override
  Widget build(BuildContext context) => ListenableBuilder(
    listenable: controller,
    builder: (context, _) {
      final observation = controller.observation;
      final now = controller.now();
      final wait = controller.retryIn();
      final limited = wait > Duration.zero;
      final canRefresh = controller.canRefresh && !limited;
      Future<void> refresh() => VisibleRefresh.manual(context);
      return Align(
        alignment: Alignment.topCenter,
        child: ConstrainedBox(
          constraints: const BoxConstraints(maxWidth: 640),
          child: ReadRefreshIndicator(
            onRefresh: refresh,
            label: 'Refresh overview',
            enabled: canRefresh,
            child: ListView(
              key: PageStorageKey(('overview', controller.origin)),
              physics: const AlwaysScrollableScrollPhysics(),
              padding: const EdgeInsets.fromLTRB(20, 12, 20, 24),
              children: [
                if (observation != null)
                  _ReadStatus(controller: controller)
                else if (controller.status == OverviewStatus.unavailable)
                  const _StatusMark(
                    label: 'Unavailable',
                    icon: Icons.cloud_off_outlined,
                  ),
                if (limited &&
                    controller.status != OverviewStatus.signInRequired)
                  Padding(
                    padding: const EdgeInsets.symmetric(vertical: 8),
                    child: Text(
                      'Rate limited · retry after ${localStamp(now.add(wait))} (local)',
                    ),
                  ),
                if (observation != null) ...[
                  const Divider(height: 1),
                  if (controller.discovery == CampaignDiscovery.stale)
                    const Text('Campaign progress is stale · refresh failed'),
                  for (final row in controller.headlines)
                    CampaignHeadline(
                      team: row.team,
                      progress: row.progress,
                      stale: row.stale &&
                          controller.discovery != CampaignDiscovery.stale,
                    ),
                  if (controller.discovery == CampaignDiscovery.incomplete)
                    const Text('Some active campaigns could not be read'),
                  if (controller.discovery == CampaignDiscovery.unavailable)
                    const Text('Campaign progress unavailable'),
                  _CountSection(
                    title: 'Needs you',
                    categories: const ['attention', 'review'],
                    counts: observation.counts,
                    openWork: openWork,
                  ),
                  _CountSection(
                    title: 'Work',
                    categories: const [
                      'total',
                      'active',
                      'queued',
                      'split',
                      'waiting',
                      'finished',
                      'unknown',
                    ],
                    counts: observation.counts,
                    openWork: openWork,
                  ),
                ] else
                  Padding(
                    padding: const EdgeInsets.only(top: 20),
                    child: switch (controller.status) {
                      OverviewStatus.loading => const ReadSkeleton.tiles(
                        label: 'Reading overview',
                      ),
                      OverviewStatus.signInRequired => ReadNotice(
                        icon: Icons.lock_outline,
                        title: 'Sign-in required',
                        message:
                            'This prototype can only read from a disposable controller that does not require sign-in.',
                        action: 'Change controller',
                        onAction: changeController,
                      ),
                      _ => ReadNotice(
                        icon: Icons.cloud_off_outlined,
                        title: 'Overview unavailable',
                        message:
                            'No observation has been received. Check the controller address and connection.',
                        action: 'Retry',
                        onAction: canRefresh ? refresh : null,
                      ),
                    },
                  ),
              ],
            ),
          ),
        ),
      );
    },
  );
}

class _StatusMark extends StatelessWidget {
  const _StatusMark({required this.label, required this.icon, this.color});
  final String label;
  final IconData icon;
  final Color? color;

  @override
  Widget build(BuildContext context) => Row(
    mainAxisSize: MainAxisSize.min,
    children: [
      Icon(
        icon,
        size: 20,
        color: color ?? Theme.of(context).colorScheme.onSurfaceVariant,
      ),
      const SizedBox(width: 6),
      Flexible(
        child: Text(label, style: Theme.of(context).textTheme.labelLarge),
      ),
    ],
  );
}

class _ReadStatus extends StatelessWidget {
  const _ReadStatus({required this.controller});
  final OverviewController controller;

  @override
  Widget build(BuildContext context) {
    final observed = controller.observation!.generatedAt;
    return ReadAgeClock(
      time: controller.lastRead!,
      observedAt: observed,
      clock: controller.now,
      builder: (context, now) {
        final live =
            controller.status == OverviewStatus.current &&
            isRecentObservation(now.difference(observed));
        return Wrap(
          spacing: 16,
          crossAxisAlignment: WrapCrossAlignment.center,
          children: [
            _StatusMark(
              label: live ? 'Live' : 'Stale',
              icon: live ? Icons.check_circle_outline : Icons.history,
              color: live ? BlueHourRoles.of(context).success : null,
            ),
            RelativeTimeLabel.read(time: controller.lastRead!, now: now),
            RelativeTimeLabel.observed(time: observed, now: now),
          ],
        );
      },
    );
  }
}

class _CountSection extends StatelessWidget {
  const _CountSection({
    required this.title,
    required this.categories,
    required this.counts,
    required this.openWork,
  });
  final String title;
  final List<String> categories;
  final Map<String, int> counts;
  final ValueChanged<String> openWork;

  @override
  Widget build(BuildContext context) {
    final type = Theme.of(context).textTheme;
    final scaler = MediaQuery.textScalerOf(context);
    return Padding(
      padding: const EdgeInsets.only(top: 20),
      child: Column(
        crossAxisAlignment: CrossAxisAlignment.start,
        children: [
          Semantics(header: true, child: Text(title, style: type.titleLarge)),
          const SizedBox(height: 10),
          LayoutBuilder(
            builder: (context, constraints) {
              const gutter = 10.0;
              // Budget for the label in scaled ems, then add tile padding.
              final half = (constraints.maxWidth - gutter) / 2;
              final minWidth =
                  28 + 9 * scaler.scale(type.labelLarge!.fontSize!);
              final width = half >= minWidth ? half : constraints.maxWidth;
              return Wrap(
                spacing: gutter,
                runSpacing: gutter,
                children: [
                  for (final category in categories)
                    SizedBox(
                      width: width,
                      child: _CountTile(
                        category: category,
                        count: counts[category]!,
                        onTap: () =>
                            openWork(category == 'total' ? 'all' : category),
                      ),
                    ),
                ],
              );
            },
          ),
        ],
      ),
    );
  }
}

class _CountTile extends StatelessWidget {
  const _CountTile({
    required this.category,
    required this.count,
    required this.onTap,
  });
  final String category;
  final int count;
  final VoidCallback onTap;

  @override
  Widget build(BuildContext context) {
    final theme = Theme.of(context);
    final colors = theme.colorScheme;
    final muted = count == 0;
    final status = muted
        ? null
        : BlueHourRoles.of(context).workCategory(category);
    final label = category == 'total' ? 'Total' : workCategoryLabels[category]!;
    final ink = muted ? colors.onSurfaceVariant : colors.onSurface;
    final shape = RoundedRectangleBorder(
      borderRadius: BorderRadius.circular(12),
      side: BorderSide(color: colors.outlineVariant),
    );
    final number = Text(
      '$count',
      key: ValueKey('count-$category'),
      style: theme.textTheme.headlineMedium!.copyWith(
        height: 1.15,
        fontWeight: FontWeight.w600,
        fontFeatures: const [FontFeature.tabularFigures()],
        color: status?.ink ?? ink,
      ),
    );
    return Semantics(
      key: ValueKey('tile-$category'),
      container: true,
      button: true,
      label: '$label, $count, open work items',
      onTap: onTap,
      child: Material(
        color: muted ? colors.surfaceContainerHighest : colors.surfaceContainer,
        shape: shape,
        child: InkWell(
          onTap: onTap,
          excludeFromSemantics: true,
          customBorder: shape,
          child: ExcludeSemantics(
            child: Padding(
              padding: const EdgeInsets.symmetric(vertical: 12, horizontal: 14),
              child: Column(
                crossAxisAlignment: CrossAxisAlignment.start,
                children: [
                  Row(
                    mainAxisAlignment: MainAxisAlignment.spaceBetween,
                    children: [
                      Flexible(
                        child: DecoratedBox(
                          decoration: BoxDecoration(
                            color: status?.fill,
                            borderRadius: BorderRadius.circular(6),
                          ),
                          child: Padding(
                            padding: EdgeInsets.symmetric(
                              horizontal: status == null ? 0 : 6,
                              vertical: 2,
                            ),
                            child: number,
                          ),
                        ),
                      ),
                      Icon(
                        Icons.chevron_right,
                        size: 18,
                        color: colors.onSurfaceVariant,
                      ),
                    ],
                  ),
                  const SizedBox(height: 6),
                  Text(
                    label,
                    style: theme.textTheme.labelLarge!.copyWith(color: ink),
                  ),
                ],
              ),
            ),
          ),
        ),
      ),
    );
  }
}
