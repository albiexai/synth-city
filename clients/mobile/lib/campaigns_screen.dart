import 'package:flutter/material.dart';

import 'blue_hour.dart';
import 'campaign_list_controller.dart';
import 'factory_client.dart';
import 'read_scaffold.dart';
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

  bool _isVisible() {
    final lifecycle = WidgetsBinding.instance.lifecycleState;
    return mounted &&
        (lifecycle == null || lifecycle == AppLifecycleState.resumed) &&
        (ModalRoute.of(context)?.isCurrent ?? true);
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
    if (campaigns.signInRequired) return const Text('Sign-in required');
    final lastRead = campaigns.lastRead;
    final failed = campaigns.failed;
    final type = Theme.of(context).textTheme;
    return CustomScrollView(
      key: const ValueKey('campaigns-list'),
      physics: const AlwaysScrollableScrollPhysics(),
      slivers: [
        SliverPadding(
          padding: const EdgeInsets.fromLTRB(20, 12, 20, 4),
          sliver: SliverToBoxAdapter(
            child: Column(
              crossAxisAlignment: CrossAxisAlignment.stretch,
              children: [
                if (campaigns.pending == CampaignRead.firstPage ||
                    (lastRead == null && failed == null && rateLimit == null))
                  const LinearProgressIndicator(
                    semanticsLabel: 'Reading campaigns',
                  ),
                if (failed == CampaignRead.firstPage)
                  Semantics(
                    liveRegion: true,
                    child: Text(
                      lastRead == null
                          ? 'Campaigns unavailable'
                          : 'Stale · refresh failed',
                      style: type.titleMedium,
                    ),
                  ),
                if (rateLimit != null)
                  Text(rateLimit)
                else if (failed == CampaignRead.firstPage)
                  Text(
                    lastRead == null
                        ? 'Check the controller connection, then refresh.'
                        : 'Showing the last successful read.',
                  ),
                if (lastRead != null) ...[
                  Text(
                    'Last successful read: ${localStamp(lastRead)} (local)',
                    style: type.bodySmall,
                  ),
                  const SizedBox(height: 8),
                  if (campaigns.items.isEmpty && !campaigns.hasMore)
                    const Text('No campaigns')
                  else
                    Text(
                      '${campaigns.items.length} loaded · ${campaigns.total} campaigns',
                      style: type.labelLarge,
                    ),
                ],
              ],
            ),
          ),
        ),
        SliverPadding(
          padding: const EdgeInsets.symmetric(horizontal: 16),
          sliver: SliverList.builder(
            itemCount: campaigns.items.length,
            itemBuilder: (_, i) {
              final campaign = campaigns.items[i];
              return _CampaignCard(
                key: ValueKey(campaign.id),
                campaign: campaign,
              );
            },
          ),
        ),
        if (campaigns.hasMore && failed != CampaignRead.firstPage)
          SliverPadding(
            padding: const EdgeInsets.fromLTRB(20, 12, 20, 0),
            sliver: SliverToBoxAdapter(
              child: Column(
                children: [
                  if (failed == CampaignRead.nextPage)
                    const Text('Could not load the next page.'),
                  if (campaigns.pending == CampaignRead.nextPage)
                    const LinearProgressIndicator(
                      semanticsLabel: 'Reading next page',
                    ),
                  OutlinedButton(
                    onPressed: refresh == null
                        ? null
                        : () => VisibleRefresh.manual(
                            context,
                            onRefresh: () =>
                                campaigns.loadMore(isVisible: _isVisible),
                          ),
                    child: Text(
                      failed == CampaignRead.nextPage
                          ? 'Retry next page'
                          : 'Load more',
                    ),
                  ),
                ],
              ),
            ),
          ),
        const SliverToBoxAdapter(child: SizedBox(height: 32)),
      ],
    );
  }
}

class _CampaignCard extends StatelessWidget {
  const _CampaignCard({super.key, required this.campaign});
  final Campaign campaign;

  @override
  Widget build(BuildContext context) {
    final theme = Theme.of(context);
    final type = theme.textTheme;
    final meta = type.bodySmall?.copyWith(
      color: theme.colorScheme.onSurfaceVariant,
    );
    final status = switch (campaign.status) {
      CampaignStatus.active => 'Active',
      CampaignStatus.finishing => 'Finishing',
      CampaignStatus.finished => 'Finished',
      CampaignStatus.unknown => 'Unknown',
    };
    final source = campaign.source;
    final finished = campaign.finishedAt;
    return Card(
      margin: const EdgeInsets.symmetric(vertical: 6),
      child: Padding(
        padding: const EdgeInsets.all(16),
        child: Column(
          crossAxisAlignment: CrossAxisAlignment.stretch,
          children: [
            Semantics(
              header: true,
              child: Text(
                campaign.teamName ?? 'Retired team',
                style: type.titleLarge,
              ),
            ),
            Text('Selector: ${campaign.selector}'),
            Text('Status: $status', style: type.labelLarge),
            const SizedBox(height: 12),
            _Progress(merged: campaign.merged, inScope: campaign.inScope),
            const SizedBox(height: 12),
            Text(
              'Started: ${localStamp(campaign.startedAt)} (local)',
              style: meta,
            ),
            if (finished != null)
              Text('Finished: ${localStamp(finished)} (local)', style: meta)
            else if (campaign.status == CampaignStatus.finished)
              Text('Finished: date not reported', style: meta),
            Text(
              source == null
                  ? 'No snapshot yet'
                  : '${source.kind == 'live' ? 'Live' : 'Frozen'} counts · as of ${localStamp(source.asOf)} (local)',
              style: meta,
            ),
          ],
        ),
      ),
    );
  }
}

class _Progress extends StatelessWidget {
  const _Progress({required this.merged, required this.inScope});
  final CampaignMeasure merged, inScope;

  static const _explanations = {
    'not_read_yet':
        'Progress not read yet. Open this campaign in the web UI to read it.',
    'no_snapshot': 'No snapshot was recorded for this campaign.',
    'before_recording': 'This campaign predates progress recording.',
  };

  Iterable<Widget> _explainMissing(TextTheme type) sync* {
    final reasons = <String?>{
      for (final measure in [merged, inScope])
        if (measure.value == null) ...[
          if (measure.reason != null || measure.reasons.isEmpty) measure.reason,
          ...measure.reasons,
        ],
    };
    for (final code in reasons) {
      if (_explanations[code] case final message?) {
        yield Text(message, style: type.titleMedium);
      }
    }
    if (reasons.any((code) => !_explanations.containsKey(code))) {
      yield Text('Progress unknown', style: type.titleMedium);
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
        if (done != null && scope != null) ...[
          Text('$done of $scope merged', style: theme.textTheme.titleMedium),
          if (scope > 0) ...[
            const SizedBox(height: 6),
            ExcludeSemantics(
              child: LinearProgressIndicator(
                value: (done / scope).clamp(0, 1).toDouble(),
                color: BlueHourRoles.of(context).success,
                backgroundColor: BlueHourRoles.of(context).accent,
              ),
            ),
          ],
        ] else ...[
          ..._explainMissing(theme.textTheme),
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
