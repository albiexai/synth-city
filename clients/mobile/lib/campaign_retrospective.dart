import 'package:flutter/material.dart';

import 'blue_hour.dart';
import 'campaign_title.dart';
import 'factory_client.dart';
import 'read_components.dart';
import 'read_scaffold.dart';
import 'relative_time.dart';
import 'visible_refresh.dart';

extension on CampaignHealth {
  bool get snapshotNotRecorded =>
      source == 'unavailable' && itemTimeReason == 'no_snapshot';
}

class CampaignRetrospective extends StatefulWidget {
  const CampaignRetrospective({
    super.key,
    required this.campaign,
    required this.client,
    required this.origin,
    required this.onSignInRequired,
  });

  final Campaign campaign;
  final FactoryClient client;
  final Uri origin;
  final VoidCallback onSignInRequired;

  @override
  State<CampaignRetrospective> createState() => _CampaignRetrospectiveState();
}

class _CampaignRetrospectiveState extends State<CampaignRetrospective> {
  ({CampaignHealth health, CampaignPace? pace, DateTime readAt})? observation;
  ReadForbidden? refusal;
  bool busy = false, signInRequired = false, failed = false, interrupted = false;

  bool get eligible =>
      !signInRequired &&
      refusal == null &&
      widget.campaign.status == CampaignStatus.finished;

  Future<void> read() async {
    final onSignInRequired = widget.onSignInRequired;
    setState(() {
      busy = true;
      interrupted = false;
    });
    try {
      final health = await widget.client.campaignHealth(
        widget.origin,
        widget.campaign,
      );
      // Do not start a second request if Back, a tab change or backgrounding
      // covered the route during the first. Refresh as a pair on return.
      if (!mounted || !VisibleRefresh.isVisible(context)) {
        interrupted = true;
        return;
      }
      final pace = await widget.client.campaignPace(
        widget.origin,
        widget.campaign,
      );
      if (!mounted) return;
      observation = (health: health, pace: pace, readAt: widget.client.now());
      failed = false;
    } on SignInRequired {
      observation = null;
      signInRequired = true;
      onSignInRequired(); // A late 401 still invalidates the session after Back.
    } on ReadForbidden catch (error) {
      observation = null;
      refusal = error;
    } on FactoryReadException {
      failed = true;
    } finally {
      if (mounted) setState(() => busy = false);
    }
  }

  @override
  Widget build(BuildContext context) => VisibleRefresh(
    scope: (widget.client, widget.origin),
    enabled: eligible,
    now: widget.client.now,
    retryIn: () => widget.client.retryIn(widget.origin),
    interrupted: () => interrupted,
    onRefresh: read,
    child: ReadScaffold(
      title: 'Retrospective',
      refreshTooltip: 'Refresh retrospective',
      refreshKey: 'retrospective-refresh',
      client: widget.client,
      origin: widget.origin,
      canRead: eligible && !busy,
      body: _body,
    ),
  );

  Widget _body(BuildContext context, VoidCallback? retry, String? rateLimit) {
    final stored = observation;
    final problem = failed || rateLimit != null;
    return ListView(
      padding: const EdgeInsets.fromLTRB(20, 12, 20, 32),
      physics: const AlwaysScrollableScrollPhysics(),
      children: [
        if (signInRequired)
          const ReadNotice(
            icon: Icons.lock_outline,
            title: 'Sign-in required',
            message:
                'This controller requires sign-in to read campaign records.',
          )
        else ...[
          CampaignTitle(widget.campaign.selector),
          Text(
            '${widget.campaign.teamName ?? 'Retired team'} · Campaign #${widget.campaign.id}',
          ),
          const SizedBox(height: 12),
          if (refusal case final error?)
            NotAllowedNotice(error)
          else if (problem && stored == null)
            ReadNotice(
              icon: Icons.cloud_off_outlined,
              title: 'Retrospective unavailable',
              message: rateLimit ?? 'The stored records could not be read.',
              action: 'Retry',
              onAction: retry,
            )
          else if (stored == null)
            const ReadSkeleton(
              label: 'Reading retrospective',
              shape: ReadSkeletonShape.detail,
            )
          else ...[
            if (problem)
              ReadStaleBanner(
                message: rateLimit == null
                    ? 'Stale · refresh failed'
                    : 'Stale · $rateLimit',
                onRetry: retry,
              ),
            RelativeReadTime(time: stored.readAt, clock: widget.client.now),
            const SizedBox(height: 12),
            if (stored.health.snapshotNotRecorded && stored.pace == null)
              const ReadNotice(
                icon: Icons.history,
                title: 'Not recorded',
                message:
                    'No final snapshot or pace summary was stored for this campaign.',
              )
            else ...[
              _HealthSection(stored.health),
              const SizedBox(height: 24),
              _PaceSection(stored.pace),
            ],
          ],
        ],
      ],
    );
  }
}

class _HealthSection extends StatelessWidget {
  const _HealthSection(this.health);
  final CampaignHealth health;

  @override
  Widget build(BuildContext context) {
    final type = Theme.of(context).textTheme;
    final total = health.items, timed = health.timed;
    final cost = health.valueUsd;
    return ReadCard(
      child: _RecordSection(
        children: [
          const _Heading('Final snapshot'),
          if (health.source == 'unavailable')
            Text(health.snapshotNotRecorded ? 'Not recorded' : 'Unavailable')
          else ...[
            if (health.asOf case final cutoff?)
              Text(
                'As of ${compactLocalTime(context, cutoff)}',
                style: type.bodySmall,
              ),
            const SizedBox(height: 12),
            if (timed != null && total != null) ...[
              Text('$timed of $total items timed', style: type.titleMedium),
              if (total > 0)
                Padding(
                  padding: const EdgeInsets.only(top: 6),
                  child: ExcludeSemantics(
                    child: LinearProgressIndicator(
                      value: timed / total,
                      color: BlueHourRoles.of(context).success,
                      backgroundColor: Theme.of(
                        context,
                      ).colorScheme.surfaceContainerHighest,
                    ),
                  ),
                ),
            ] else
              Text(switch (health.itemTimeReason) {
                'snapshot_without_item_time' || 'no_snapshot' =>
                  'Item timing: not recorded',
                _ => 'Item timing: unavailable',
              }),
            const SizedBox(height: 12),
            Text(
              cost == null
                  ? 'Cost: unavailable'
                  : 'Recorded cost: ${cost > 0 && cost < 0.01 ? 'under \$0.01' : '\$${cost.toStringAsFixed(2)}'}${health.costCoverage == 'partial' ? ' (partial coverage)' : ''}',
            ),
          ],
        ],
      ),
    );
  }
}

// Keep Android from collecting all body text into a parent that is announced
// before its section and finding headings.
class _RecordSection extends StatelessWidget {
  const _RecordSection({required this.children});
  final List<Widget> children;

  @override
  Widget build(BuildContext context) => Semantics(
    container: true,
    explicitChildNodes: true,
    child: Column(
      crossAxisAlignment: CrossAxisAlignment.stretch,
      children: children,
    ),
  );
}

class _Heading extends StatelessWidget {
  const _Heading(this.text);
  final String text;
  @override
  Widget build(BuildContext context) => Semantics(
    container: true,
    header: true,
    child: Text(text, style: Theme.of(context).textTheme.titleLarge),
  );
}

class _PaceSection extends StatelessWidget {
  const _PaceSection(this.pace);
  final CampaignPace? pace;

  @override
  Widget build(BuildContext context) {
    final summary = pace;
    final type = Theme.of(context).textTheme;
    final caption = type.bodySmall?.copyWith(
      color: Theme.of(context).colorScheme.onSurfaceVariant,
    );
    return _RecordSection(
      children: [
        const _Heading('Pace summary'),
        if (summary == null)
          const Text('Not recorded')
        else ...[
          Text(
            '${summary.authorLabel} · ${compactLocalTime(context, summary.createdAt)}',
            style: caption,
          ),
          Text(
            'Snapshot v${summary.snapshotVersion}${summary.stale ? ' · a newer snapshot exists' : ''}',
            style: caption,
          ),
          for (final finding in summary.findings) ...[
            const SizedBox(height: 16),
            Semantics(
              container: true,
              header: true,
              child: Text(finding.title, style: type.titleMedium),
            ),
            const SizedBox(height: 4),
            Text(finding.reading),
            for (final figure in finding.figures)
              Padding(
                padding: const EdgeInsets.only(top: 6),
                child: Text(
                  '${figure.label}: ${figure.value} ${figure.unit}'
                  '${figure.coverage == null ? '' : ' · ${figure.coverage} coverage'}'
                  '${figure.sampleCount == null ? '' : ' · n=${figure.sampleCount}'}',
                  style: caption,
                ),
              ),
          ],
        ],
      ],
    );
  }
}
