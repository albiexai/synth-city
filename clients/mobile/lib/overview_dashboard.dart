import 'package:flutter/material.dart';

import 'attention_preview.dart';
import 'blue_hour.dart';
import 'campaign_headline.dart';
import 'campaign_title.dart';
import 'factory_client.dart' show hostStaleAfter;
import 'overview_status_strip.dart';
import 'overview_controller.dart';
import 'read_components.dart';
import 'read_scaffold.dart' show ReadRefreshIndicator;
import 'relative_time.dart';
import 'visible_refresh.dart';
import 'work_screens.dart' show workCategoryLabels;

/// The navigation shell owns the branded app bar and visible-route scheduler.
class OverviewDashboard extends StatelessWidget {
  const OverviewDashboard({
    super.key,
    required this.controller,
    required this.openWork,
    required this.openCampaign,
    required this.openItem,
    required this.changeController,
    this.checkSignIn,
  });

  final OverviewController controller;
  final void Function(String category, {int? campaignId}) openWork;
  final ValueChanged<int> openCampaign;
  final ValueChanged<int> openItem;
  final VoidCallback changeController;
  final VoidCallback? checkSignIn;

  @override
  Widget build(BuildContext context) => ListenableBuilder(
    listenable: controller,
    builder: (context, _) {
      final observation = controller.observation;
      final notice = controller.version.notice;
      final lastRead = controller.lastRead;
      final wait = controller.retryIn();
      final limited = wait > Duration.zero;
      final canRefresh = controller.canRefresh && !limited;
      Future<void> refresh() {
        controller.readHostAgain();
        return VisibleRefresh.manual(context);
      }
      final rateMessage = limited
          ? 'Rate limited · retry after ${compactLocalTime(context, controller.now().add(wait))} (local)'
          : null;
      final cachedMessage = controller.status == OverviewStatus.stale
          ? 'Refresh failed. Showing the last overview.'
          : controller.discovery == CampaignDiscovery.stale
              ? 'Showing the last active campaign list.'
              : controller.headlines.any((row) => row.stale)
                  ? 'Some campaign progress could not be refreshed.'
                  : null;
      final bannerMessage = rateMessage == null
          ? cachedMessage
          : '${cachedMessage ?? 'Showing the last overview.'} $rateMessage';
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
                if (observation != null && lastRead != null) ...[
                  if (notice != null)
                    Padding(
                      padding: const EdgeInsets.only(bottom: 12),
                      child: ReadNotice(
                        icon: Icons.info_outline,
                        title: notice.title,
                        message: notice.message,
                      ),
                    ),
                  ReadAgeClock(
                    time: lastRead,
                    observedAt: observation.generatedAt,
                    clock: controller.now,
                    builder: (context, now) {
                      final fresh = !limited && controller.status == OverviewStatus.current &&
                          isRecentObservation(now.difference(observation.generatedAt));
                      final counts = observation.counts;
                      final preview = observation.attentionPreview;
                      final clear = fresh && preview.complete && preview.rows.isEmpty &&
                          preview.contextNote == null && counts['attention'] == 0 &&
                          counts['review'] == 0 && counts['unknown'] == 0;
                      return Column(
                        crossAxisAlignment: CrossAxisAlignment.stretch,
                        children: [
                          OverviewStatusStrip(
                            observation: observation,
                            lastRead: lastRead,
                            now: now,
                            fresh: fresh,
                          ),
                          if (bannerMessage != null)
                            ReadStaleBanner(
                              message: bannerMessage,
                              onRetry: canRefresh ? refresh : null,
                            ),
                          const _SectionHeading('Needs you'),
                          if (clear)
                            Semantics(
                              container: true,
                              child: const Text('No work items need attention or review.'),
                            )
                          else ...[
                            _CountGrid(
                              categories: const ['attention', 'review'],
                              counts: counts,
                              openWork: openWork,
                              maxColumns: 2,
                            ),
                            AttentionSection(
                              preview: preview,
                              fresh: fresh,
                              emptyLabel: 'No item-specific reminder reported.',
                              onOpen: (reason) => openItem(reason.workItemId!),
                            ),
                          ],
                        ],
                      );
                    },
                  ),
                  if (controller.hostShown) _HostSection(controller),
                  if (controller.headlines.isNotEmpty ||
                      controller.campaignRefusal != null ||
                      controller.discovery != CampaignDiscovery.current) ...[
                    const _SectionHeading('Active campaigns'),
                    if (controller.campaignRefusal case final refusal?)
                      NotAllowedNotice(refusal),
                    for (final row in controller.headlines)
                      Padding(
                        padding: const EdgeInsets.only(bottom: 8),
                        child: OverviewCampaignCard(
                          headline: row,
                          stale: row.stale || controller.discovery == CampaignDiscovery.stale,
                          onOpen: row.campaignId != null &&
                                  controller.discovery != CampaignDiscovery.stale
                              ? () => openCampaign(row.campaignId!)
                              : null,
                        ),
                      ),
                    if (controller.discovery == CampaignDiscovery.incomplete)
                      const Text('Some active campaigns could not be read'),
                    if (controller.discovery == CampaignDiscovery.unavailable)
                      const Text('Campaign progress unavailable'),
                  ],
                  ..._workSection(context),
                ] else ...[
                  if (rateMessage != null && controller.status != OverviewStatus.signInRequired)
                    Padding(
                      padding: const EdgeInsets.symmetric(vertical: 8),
                      child: Text(rateMessage),
                    ),
                  Padding(
                    padding: const EdgeInsets.only(top: 20),
                    child: switch (controller.status) {
                      OverviewStatus.loading => const ReadSkeleton.tiles(
                        label: 'Reading overview',
                      ),
                      OverviewStatus.forbidden => NotAllowedNotice(
                        controller.refusal!,
                        changeController: changeController,
                      ),
                      OverviewStatus.signInRequired => ReadNotice(
                        icon: Icons.lock_outline,
                        title: 'Sign-in required',
                        message:
                            'Check the factory address to sign in with GitHub.',
                        action: checkSignIn == null ? 'Factories' : 'Check sign-in',
                        onAction: checkSignIn ?? changeController,
                        primaryAction: true,
                      ),
                      OverviewStatus.unavailable when notice != null && !limited =>
                        ReadNotice(
                          icon: Icons.info_outline,
                          title: notice.title,
                          message: notice.message,
                          action: 'Retry',
                          onAction: canRefresh ? refresh : null,
                          primaryAction: true,
                        ),
                      _ => ReadNotice(
                        icon: Icons.cloud_off_outlined,
                        title: 'Overview unavailable',
                        message:
                            'No observation has been received. Check the controller address and connection.',
                        action: 'Retry',
                        onAction: canRefresh ? refresh : null,
                        primaryAction: true,
                      ),
                    },
                  ),
                ],
              ],
            ),
          ),
        ),
      );
    },
  );

  List<Widget> _workSection(BuildContext context) {
    final counts = controller.workCounts;
    final campaign = controller.workCampaign;
    final allTime = controller.allTime;
    final selected = allTime ? null : campaign;
    void open(String category) => openWork(category, campaignId: selected?.id);

    return [
      _SectionHeading(
        selected == null ? 'Work' : 'Work · ${CampaignTitle(selected.selector).name}',
        action: counts == null
            ? null
            : TextButton(
                key: const ValueKey('tile-total'),
                onPressed: () => open('all'),
                style: TextButton.styleFrom(
                  foregroundColor: Theme.of(context).colorScheme.primary,
                  minimumSize: const Size(48, 48),
                ),
                child: Text('View all ${counts['total']}'),
              ),
      ),
      switch (controller.workScope) {
        OverviewWorkScope.loading => const Text('Checking campaign scope…'),
        OverviewWorkScope.noCampaign => const Text('All time · No active campaign'),
        OverviewWorkScope.multiple => const Text('All time · Multiple active campaigns'),
        OverviewWorkScope.unknown => allTime
            ? const Text('All time · Campaign scope unknown')
            : Align(
                alignment: AlignmentDirectional.centerStart,
                child: TextButton(
                  onPressed: () => controller.selectAllTime(true),
                  child: const Text('Show all time'),
                ),
              ),
        OverviewWorkScope.campaign => Wrap(
          spacing: 8,
          runSpacing: 6,
          children: [
            for (final (label, value) in [('This campaign', false), ('All time', true)])
              ChoiceChip(
                label: Text(label),
                selected: allTime == value,
                onSelected: (_) => controller.selectAllTime(value),
              ),
          ],
        ),
      },
      const SizedBox(height: 8),
      if (counts != null)
        _CountGrid(
          categories: [
            'active', 'queued', 'split', 'waiting', 'deferred', 'finished',
            if (counts['unknown']! > 0) 'unknown',
          ],
          counts: counts,
          openWork: open,
          maxColumns: 3,
        )
      else if (controller.workScope != OverviewWorkScope.loading)
        const Text('Campaign work counts unknown'),
    ];
  }
}

class _HostSection extends StatelessWidget {
  const _HostSection(this.controller);
  final OverviewController controller;

  @override
  Widget build(BuildContext context) => ReadAgeClock(
    time: controller.hostRead ?? controller.now(),
    observedAt: controller.hostRead ?? controller.now(),
    clock: controller.now,
    builder: (context, now) {
      final host = controller.host;
      final read = controller.hostRead;
      final old = read != null &&
          now.difference(read) + (host?.sampleAge ?? Duration.zero) >= hostStaleAfter;
      final current = !controller.hostFailed && !old;
      final lines = [
        if (controller.hostFailed) 'The host state could not be read.',
        if (!controller.hostFailed && old) 'The state of the host is not known',
        if (host != null && !host.supported)
          'This controller does not report the host. Update it to v4.8.'
        else if (host != null) ...[
          if (!current) 'Read at ${compactLocalTime(context, read!)}:',
          if (current && host.problems.isEmpty) 'Host healthy',
          ...host.problems,
          if (host.away case final away?)
            'Last away: ${compactLocalTime(context, away.from)} to '
                '${compactLocalTime(context, away.to)}. ${away.why}',
          if (host.notStarted.isNotEmpty) 'Not started yet: ${host.notStarted.join(', ')}',
        ],
      ];
      return Semantics(
        container: true,
        child: Column(
          crossAxisAlignment: CrossAxisAlignment.stretch,
          children: [
            const _SectionHeading('Host'),
            for (final line in lines)
              Padding(padding: const EdgeInsets.only(bottom: 6), child: Text(line)),
          ],
        ),
      );
    },
  );
}

class _SectionHeading extends StatelessWidget {
  const _SectionHeading(this.title, {this.action});
  final String title;
  final Widget? action;

  @override
  Widget build(BuildContext context) {
    final heading = Semantics(
      container: true,
      header: true,
      child: Text(title, style: Theme.of(context).textTheme.labelMedium),
    );
    return Padding(
      padding: EdgeInsets.only(top: 16, bottom: action == null ? 8 : 0),
      child: action == null
          ? heading
          : OverflowBar(
              alignment: MainAxisAlignment.spaceBetween,
              children: [heading, action!],
            ),
    );
  }
}

class _CountGrid extends StatelessWidget {
  const _CountGrid({
    required this.categories,
    required this.counts,
    required this.openWork,
    required this.maxColumns,
  });
  final List<String> categories;
  final Map<String, int> counts;
  final ValueChanged<String> openWork;
  final int maxColumns;

  @override
  Widget build(BuildContext context) {
    final labelSize = MediaQuery.textScalerOf(context)
        .scale(Theme.of(context).textTheme.labelLarge!.fontSize!);
    return LayoutBuilder(
      builder: (context, constraints) {
        const gap = 8.0;
        // Needs attention is the longest label; Work labels need less room.
        final minWidth = 28 + (maxColumns == 2 ? 8.5 : 5.5) * labelSize;
        final columns = ((constraints.maxWidth + gap) / (minWidth + gap))
            .floor().clamp(1, maxColumns);
        final width = (constraints.maxWidth - gap * (columns - 1)) / columns;
        return Wrap(
          spacing: gap,
          runSpacing: gap,
          children: [
            for (final category in categories)
              SizedBox(
                width: width,
                child: _CountTile(
                  category: category,
                  count: counts[category]!,
                  onTap: () => openWork(category),
                ),
              ),
          ],
        );
      },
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
    final roles = BlueHourRoles.of(context);
    final urgent = !muted && (category == 'attention' || category == 'review');
    final label = workCategoryLabels[category]!;
    final ink = muted ? colors.onSurfaceVariant : colors.onSurface;
    final shape = RoundedRectangleBorder(
      borderRadius: BorderRadius.circular(12),
      side: BorderSide(color: urgent ? roles.warning : colors.outlineVariant),
    );
    final number = Text(
      '$count',
      key: ValueKey('count-$category'),
      style: theme.textTheme.headlineMedium!.copyWith(
        height: 1.15,
        fontWeight: FontWeight.w600,
        fontFeatures: const [FontFeature.tabularFigures()],
        color: ink,
      ),
    );
    return Semantics(
      key: ValueKey('tile-$category'),
      container: true,
      button: true,
      label: '$label, $count, open work items',
      onTap: onTap,
      child: Material(
        color: urgent
            ? Color.alphaBlend(roles.warning.withValues(alpha: 0.1), colors.surfaceContainer)
            : colors.surfaceContainer,
        shape: shape,
        child: InkWell(
          onTap: onTap,
          excludeFromSemantics: true,
          customBorder: shape,
          child: ExcludeSemantics(
            child: Padding(
              padding: const EdgeInsets.symmetric(vertical: 10, horizontal: 12),
              child: Column(
                crossAxisAlignment: CrossAxisAlignment.start,
                children: [
                  Row(
                    mainAxisAlignment: MainAxisAlignment.spaceBetween,
                    children: [
                      Flexible(child: number),
                      Icon(
                        switch (category) {
                          'attention' when urgent => Icons.error_outline,
                          'review' when urgent => Icons.rate_review_outlined,
                          'active' when !muted => Icons.play_circle_outline,
                          'finished' => Icons.check,
                          _ => Icons.chevron_right,
                        },
                        size: 18,
                        color: urgent
                            ? (theme.brightness == Brightness.dark ? roles.warning : roles.onWarning)
                            : category == 'active' && !muted
                                ? roles.success
                                : colors.onSurfaceVariant,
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
