import 'package:flutter/material.dart';

import 'blue_hour.dart';
import 'campaign_list_controller.dart';
import 'campaign_retrospective.dart';
import 'campaign_title.dart';
import 'factory_client.dart';
import 'navigation_controls.dart';
import 'read_components.dart';
import 'read_scaffold.dart';
import 'relative_time.dart';
import 'visible_refresh.dart';

class CampaignsScreen extends StatefulWidget {
  const CampaignsScreen({
    super.key,
    required this.client,
    required this.origin,
    required this.onSignInRequired,
  });

  final FactoryClient client;
  final Uri origin;
  final VoidCallback onSignInRequired;

  @override
  State<CampaignsScreen> createState() => _CampaignsScreenState();
}

class _CampaignsScreenState extends State<CampaignsScreen> {
  late final campaigns = CampaignListController(
    widget.client,
    widget.origin,
    onSignInRequired: widget.onSignInRequired,
  );

  bool interrupted = false;

  bool _isVisible() {
    interrupted = !mounted || !VisibleRefresh.isVisible(context);
    return !interrupted;
  }

  @override
  void dispose() {
    campaigns.dispose();
    super.dispose();
  }

  @override
  Widget build(BuildContext context) => ListenableBuilder(
    listenable: campaigns,
    builder: (context, _) => VisibleRefresh(
      scope: (widget.client, widget.origin),
      now: widget.client.now,
      retryIn: () => widget.client.retryIn(widget.origin),
      enabled: campaigns.eligible,
      onRefresh: () => campaigns.refresh(isVisible: _isVisible),
      interrupted: () => interrupted,
      child: ReadScaffold(
        title: 'Campaigns',
        refreshTooltip: 'Refresh campaigns',
        refreshKey: 'campaigns-refresh',
        client: widget.client,
        origin: widget.origin,
        canRead: campaigns.canRefresh,
        body: _list,
      ),
    ),
  );

  Widget _list(BuildContext context, VoidCallback? refresh, String? rateLimit) {
    final lastRead = campaigns.lastRead;
    final failed = campaigns.failed;
    final unavailable =
        failed == CampaignRead.firstPage ||
        (rateLimit != null && failed != CampaignRead.nextPage);
    final empty = campaigns.items.isEmpty && !campaigns.hasMore;
    final type = Theme.of(context).textTheme;
    return CustomScrollView(
      key: const ValueKey('campaigns-list'),
      physics: const AlwaysScrollableScrollPhysics(),
      slivers: [
        SliverPadding(
          padding: const EdgeInsets.fromLTRB(20, 12, 20, 10),
          sliver: SliverToBoxAdapter(
            child: Column(
              crossAxisAlignment: CrossAxisAlignment.stretch,
              children: [
                if (campaigns.signInRequired)
                  ReadNotice(
                    icon: Icons.lock_outline,
                    title: 'Sign-in required',
                    message:
                        'This controller requires sign-in to read campaigns.',
                    action: 'Change controller',
                    primaryAction: true,
                    onAction: ShellActions.of(context)?.changeController,
                  )
                else if (campaigns.refusal case final refusal?)
                  NotAllowedNotice(refusal)
                else if (lastRead != null && unavailable)
                  ReadStaleBanner(
                    message: rateLimit == null
                        ? 'Stale · refresh failed'
                        : 'Stale · $rateLimit',
                    onRetry: refresh,
                  )
                else if (unavailable)
                  ReadNotice(
                    icon: Icons.cloud_off_outlined,
                    title: 'Controller unavailable',
                    message:
                        rateLimit ??
                        'Check the controller address and connection.',
                    action: 'Retry',
                    primaryAction: true,
                    onAction: refresh,
                  )
                else if (lastRead == null)
                  const ReadSkeleton(label: 'Reading campaigns'),
                if (lastRead != null) ...[
                  Wrap(
                    spacing: 16,
                    crossAxisAlignment: WrapCrossAlignment.center,
                    children: [
                      if (!empty)
                        Text(
                          '${campaigns.items.length} loaded · ${campaigns.total} ${campaigns.total == 1 ? 'campaign' : 'campaigns'}',
                          style: type.labelLarge,
                        ),
                      RelativeReadTime(
                        time: lastRead,
                        clock: widget.client.now,
                      ),
                    ],
                  ),
                  if (empty && !unavailable)
                    ReadNotice(
                      icon: Icons.flag_outlined,
                      title: 'No campaigns',
                      message:
                          'The controller has no active or finished campaigns.',
                      action: rateLimit == null ? 'Refresh' : null,
                      onAction: refresh,
                    ),
                ],
              ],
            ),
          ),
        ),
        SliverPadding(
          padding: const EdgeInsets.symmetric(horizontal: 20),
          sliver: SliverList.separated(
            separatorBuilder: (_, _) => const SizedBox(height: 10),
            itemCount: campaigns.items.length,
            itemBuilder: (_, i) {
              final campaign = campaigns.items[i];
              return _CampaignCard(
                key: ValueKey(campaign.id),
                campaign: campaign,
                openRetrospective: campaign.status != CampaignStatus.finished
                    ? null
                    : () => Navigator.of(context).push(
                        mobileRoute<void>(
                          context,
                          (_) => CampaignRetrospective(
                            campaign: campaign,
                            client: widget.client,
                            origin: widget.origin,
                            onSignInRequired: widget.onSignInRequired,
                          ),
                        ),
                      ),
              );
            },
          ),
        ),
        if (campaigns.hasMore && failed != CampaignRead.firstPage)
          SliverPadding(
            padding: const EdgeInsets.fromLTRB(20, 12, 20, 0),
            sliver: SliverToBoxAdapter(
              child: _nextPage(context, refresh, rateLimit),
            ),
          ),
        const SliverToBoxAdapter(child: SizedBox(height: 32)),
      ],
    );
  }

  Widget _nextPage(
    BuildContext context,
    VoidCallback? refresh,
    String? rateLimit,
  ) {
    if (campaigns.pending == CampaignRead.nextPage) {
      return const ReadSkeleton(label: 'Reading next page');
    }
    final load = refresh == null
        ? null
        : () => VisibleRefresh.manual(
            context,
            onRefresh: () => campaigns.loadMore(isVisible: _isVisible),
          );
    if (campaigns.failed == CampaignRead.nextPage) {
      return ReadStaleBanner(
        message:
            'Could not load the next page. ${rateLimit ?? 'Showing loaded campaigns.'}',
        onRetry: load,
      );
    }
    return OutlinedButton(
      style: OutlinedButton.styleFrom(minimumSize: const Size(48, 48)),
      onPressed: load,
      child: const Text('Load more'),
    );
  }
}

class _CampaignCard extends StatelessWidget {
  const _CampaignCard({
    super.key,
    required this.campaign,
    required this.openRetrospective,
  });
  final Campaign campaign;
  final VoidCallback? openRetrospective;

  @override
  Widget build(BuildContext context) {
    final theme = Theme.of(context);
    final type = theme.textTheme;
    final meta = type.bodySmall?.copyWith(
      color: theme.colorScheme.onSurfaceVariant,
    );
    final status = switch (campaign.status) {
      CampaignStatus.active => const StatusChip(
        label: 'Active',
        icon: Icons.play_circle_outline,
        tone: ChipTone.success,
      ),
      CampaignStatus.finishing => const StatusChip(
        label: 'Finishing',
        icon: Icons.timelapse,
      ),
      CampaignStatus.finished => const StatusChip(
        label: 'Finished',
        icon: Icons.check_circle_outline,
        tone: ChipTone.success,
      ),
      CampaignStatus.unknown => const StatusChip(
        label: 'Unknown',
        icon: Icons.help_outline,
      ),
    };
    final source = campaign.source;
    final finished = campaign.finishedAt;
    String date(DateTime instant) => compactLocalTime(context, instant);

    return ReadCard(
      child: Column(
        crossAxisAlignment: CrossAxisAlignment.stretch,
        children: [
          CampaignTitle(campaign.selector),
          const SizedBox(height: 6),
          Wrap(
            spacing: 10,
            runSpacing: 4,
            crossAxisAlignment: WrapCrossAlignment.center,
            children: [status, Text(campaign.teamName ?? 'Retired team')],
          ),
          const SizedBox(height: 14),
          _Progress(
            merged: campaign.merged,
            inScope: campaign.inScope,
            hasSource: source != null,
          ),
          const SizedBox(height: 6),
          Text(
            source == null
                ? 'No snapshot yet'
                : 'Counts from a ${source.kind} snapshot · as of ${date(source.asOf)}',
            style: meta,
          ),
          const SizedBox(height: 12),
          Text('Started: ${date(campaign.startedAt)}', style: meta),
          if (finished != null)
            Text('Finished: ${date(finished)}', style: meta)
          else if (campaign.status == CampaignStatus.finished)
            Text('Finished: date not reported', style: meta),
          if (openRetrospective != null) ...[
            const Divider(height: 17),
            Align(
              alignment: AlignmentDirectional.centerStart,
              child: TextButton.icon(
                key: ValueKey('open-retrospective-${campaign.id}'),
                onPressed: openRetrospective,
                style: TextButton.styleFrom(minimumSize: const Size(48, 48)),
                icon: const Icon(Icons.history, size: 20),
                label: Text(
                  'View retrospective',
                  semanticsLabel:
                      'View retrospective for ${CampaignTitle(campaign.selector).name}',
                ),
              ),
            ),
          ],
        ],
      ),
    );
  }
}

class _Progress extends StatelessWidget {
  const _Progress({
    required this.merged,
    required this.inScope,
    required this.hasSource,
  });
  final CampaignMeasure merged, inScope;
  final bool hasSource;

  static const _explanations = {
    'not_read_yet':
        'Progress not read yet. Open this campaign in the web UI to read it.',
    'no_snapshot': 'No snapshot was recorded for this campaign.',
    'before_recording': 'This campaign predates progress recording.',
  };

  Iterable<Widget> _explanationsFor(TextTheme type) sync* {
    final reasons = <String?>{
      for (final measure in [merged, inScope]) ...[
        if (measure.reason != null ||
            (measure.value == null && measure.reasons.isEmpty))
          measure.reason,
        ...measure.reasons,
      ],
    };
    for (final code in reasons) {
      if (_explanations[code] case final message?) {
        yield Text(message, style: type.titleMedium);
      }
    }
    if (reasons.any((code) => !_explanations.containsKey(code))) {
      if (merged.value == null || inScope.value == null) {
        yield Text('Progress unknown', style: type.titleMedium);
      }
      for (final code in reasons) {
        if (code != null && !_explanations.containsKey(code)) {
          yield Text(code, style: type.bodySmall);
        }
      }
    }
  }

  @override
  Widget build(BuildContext context) {
    final theme = Theme.of(context);
    final done = merged.value;
    final scope = inScope.value;
    return Column(
      crossAxisAlignment: CrossAxisAlignment.stretch,
      children: [
        if (done != null && scope != null)
          Semantics(
            container: true,
            excludeSemantics: true,
            label: 'Campaign progress',
            value: '$done of $scope merged',
            child: Column(
              crossAxisAlignment: CrossAxisAlignment.stretch,
              children: [
                Text(
                  '$done of $scope merged',
                  style: theme.textTheme.titleLarge?.copyWith(
                    fontFeatures: const [FontFeature.tabularFigures()],
                    fontWeight: FontWeight.w600,
                  ),
                ),
                if (scope > 0 && hasSource) ...[
                  const SizedBox(height: 6),
                  LinearProgressIndicator(
                    value: (done / scope).clamp(0, 1).toDouble(),
                    color: BlueHourRoles.of(context).success,
                    backgroundColor: BlueHourRoles.of(context).accent,
                  ),
                ],
              ],
            ),
          ),
        ..._explanationsFor(theme.textTheme),
        if (done == null || scope == null) ...[
          if (done != null) Text('Merged: $done'),
          if (scope != null) Text('In scope: $scope'),
        ],
        if ((merged.unknownCount ?? 0) > 0)
          Text('Merged: ${merged.unknownCount} unknown'),
        if ((inScope.unknownCount ?? 0) > 0)
          Text('In scope: ${inScope.unknownCount} unknown'),
      ],
    );
  }
}
