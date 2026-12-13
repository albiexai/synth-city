import 'package:flutter/material.dart';

import 'blue_hour.dart';
import 'factory_client.dart' show ReadForbidden;

const _radius = BorderRadius.all(Radius.circular(12));

ButtonStyle _readActionStyle(BuildContext context) {
  final primary = Theme.of(context).colorScheme.primary;
  final still = MediaQuery.disableAnimationsOf(context);
  return ButtonStyle(
    minimumSize: const WidgetStatePropertyAll(Size(48, 48)),
    foregroundColor: WidgetStateProperty.resolveWith(
      (states) => states.contains(WidgetState.disabled) ? null : primary,
    ),
    side: WidgetStateProperty.resolveWith(
      (states) => states.contains(WidgetState.focused)
          ? BorderSide(color: primary, width: 2)
          : null,
    ),
    animationDuration: still ? Duration.zero : null,
    splashFactory: still ? NoSplash.splashFactory : null,
    overlayColor: still
        ? WidgetStatePropertyAll(primary.withValues(alpha: 0))
        : null,
    // Replace the moving ink with an immediate change of surface color.
    backgroundColor: still
        ? WidgetStateProperty.resolveWith(
            (states) => states.contains(WidgetState.pressed)
                ? primary.withValues(alpha: 0.1)
                : null,
          )
        : null,
  );
}

/// The header, when present, is outside the card's action and owns its padding.
class ReadCard extends StatelessWidget {
  const ReadCard({
    super.key,
    required this.child,
    this.onTap,
    this.actionKey,
    this.selected = false,
    this.padding = const EdgeInsets.all(14),
    this.header,
  });

  final Widget child;
  final VoidCallback? onTap;
  final Key? actionKey;
  final bool selected;
  final EdgeInsetsGeometry padding;
  final Widget? header;

  @override
  Widget build(BuildContext context) {
    final colors = Theme.of(context).colorScheme;
    final body = Padding(padding: padding, child: child);
    final content = onTap == null
        ? body
        : _CardAction(
            actionKey: actionKey,
            selected: selected,
            onTap: onTap!,
            child: body,
          );
    return Material(
      color: selected
          ? BlueHourRoles.of(context).accent
          : colors.surfaceContainer,
      shape: RoundedRectangleBorder(
        borderRadius: _radius,
        side: BorderSide(
          color: selected ? colors.primary : colors.outlineVariant,
        ),
      ),
      animationDuration: Duration.zero,
      child: header == null
          ? content
          : Column(
              crossAxisAlignment: CrossAxisAlignment.stretch,
              mainAxisSize: MainAxisSize.min,
              children: [header!, content],
            ),
    );
  }
}

class _CardAction extends StatelessWidget {
  const _CardAction({
    required this.actionKey,
    required this.selected,
    required this.onTap,
    required this.child,
  });

  final Key? actionKey;
  final bool selected;
  final VoidCallback onTap;
  final Widget child;

  @override
  Widget build(BuildContext context) {
    final theme = Theme.of(context);
    final colors = theme.colorScheme;
    final action = TextButton(
      key: actionKey,
      onPressed: onTap,
      style: _readActionStyle(context).copyWith(
        alignment: AlignmentDirectional.centerStart,
        padding: const WidgetStatePropertyAll(EdgeInsets.zero),
        shape: const WidgetStatePropertyAll(
          RoundedRectangleBorder(borderRadius: _radius),
        ),
        textStyle: WidgetStatePropertyAll(theme.textTheme.bodyMedium),
        foregroundColor: WidgetStatePropertyAll(colors.onSurface),
      ),
      child: child,
    );
    return selected
        ? MergeSemantics(child: Semantics(selected: true, child: action))
        : action;
  }
}

enum ChipTone { quiet, success, warning }

class StatusChip extends StatelessWidget {
  const StatusChip({
    super.key,
    required this.label,
    required this.icon,
    this.tone = ChipTone.quiet,
  });

  final String label;
  final IconData icon;
  final ChipTone tone;

  @override
  Widget build(BuildContext context) {
    final theme = Theme.of(context);
    final roles = BlueHourRoles.of(context);
    final colors = theme.colorScheme;
    final light = theme.brightness == Brightness.light;
    // The amber token is a fill, not a readable foreground on the light page.
    // Shade the light inks with Blue Hour foreground; retain each status hue.
    final (tint, ink) = switch (tone) {
      ChipTone.quiet => (colors.secondary, colors.secondary),
      ChipTone.success => (
        roles.success,
        light
            ? Color.alphaBlend(colors.onSurface.withValues(alpha: .22), roles.success)
            : roles.success,
      ),
      ChipTone.warning => (
        roles.warning,
        light
            ? Color.alphaBlend(roles.onWarning.withValues(alpha: .54), roles.warning)
            : roles.warning,
      ),
    };
    return DecoratedBox(
      decoration: BoxDecoration(
        color: tint.withValues(alpha: .09),
        border: Border.all(color: ink),
        borderRadius: const BorderRadius.all(Radius.circular(8)),
      ),
      child: Padding(
        padding: const EdgeInsets.symmetric(horizontal: 8, vertical: 4),
        child: Row(
          mainAxisSize: MainAxisSize.min,
          children: [
            Icon(icon, size: 16, color: ink),
            const SizedBox(width: 6),
            Flexible(
              child: Text(
                label,
                style: theme.textTheme.labelLarge!.copyWith(color: ink),
              ),
            ),
          ],
        ),
      ),
    );
  }
}

class NotAllowedNotice extends StatelessWidget {
  const NotAllowedNotice(this.refusal, {this.changeController, super.key});

  final ReadForbidden refusal;
  final VoidCallback? changeController;

  @override
  Widget build(BuildContext context) => ReadNotice(
    icon: Icons.lock_outline,
    title: 'Not allowed',
    message: [
      'You don’t have permission to view this information.',
      if (refusal.code != null) 'Reason: ${refusal.code}',
    ].join('\n'),
    action: changeController == null ? null : 'Change controller',
    onAction: changeController,
    primaryAction: true,
  );
}

class ReadNotice extends StatelessWidget {
  const ReadNotice({
    super.key,
    required this.icon,
    required this.title,
    required this.message,
    this.action,
    this.onAction,
    this.primaryAction = false,
  }) : assert(onAction == null || action != null);

  final IconData icon;
  final String title, message;
  final String? action;
  final VoidCallback? onAction;
  final bool primaryAction;

  @override
  Widget build(BuildContext context) {
    final theme = Theme.of(context);
    return ReadCard(
      child: Column(
        crossAxisAlignment: CrossAxisAlignment.start,
        children: [
          Row(
            crossAxisAlignment: CrossAxisAlignment.start,
            children: [
              Icon(icon, color: theme.colorScheme.onSurfaceVariant),
              const SizedBox(width: 10),
              Expanded(
                child: Semantics(
                  header: true,
                  liveRegion: true,
                  child: Text(title, style: theme.textTheme.titleLarge),
                ),
              ),
            ],
          ),
          const SizedBox(height: 8),
          Text(message, style: theme.textTheme.bodyMedium),
          if (action != null) ...[
            const SizedBox(height: 12),
            if (primaryAction)
              FilledButton(
                onPressed: onAction,
                style: FilledButton.styleFrom(
                  minimumSize: const Size(48, 48),
                  animationDuration: Duration.zero,
                  splashFactory: NoSplash.splashFactory,
                ),
                child: Text(action!),
              )
            else
              OutlinedButton(
                onPressed: onAction,
                style: _readActionStyle(context),
                child: Text(action!),
              ),
          ],
        ],
      ),
    );
  }
}

/// Keeps the last successful read visible, with its recovery action beside it.
class ReadStaleBanner extends StatelessWidget {
  const ReadStaleBanner({super.key, required this.message, this.onRetry});

  final String message;
  final VoidCallback? onRetry;

  @override
  Widget build(BuildContext context) {
    final theme = Theme.of(context);
    return Material(
      color: theme.colorScheme.surfaceContainerHighest,
      borderRadius: _radius,
      child: Padding(
        padding: const EdgeInsetsDirectional.fromSTEB(12, 4, 4, 4),
        child: Row(
          children: [
            Icon(Icons.history, size: 18, color: theme.colorScheme.onSurfaceVariant),
            const SizedBox(width: 8),
            Expanded(
              child: Semantics(
                container: true,
                liveRegion: true,
                child: Text(message, style: theme.textTheme.bodyMedium),
              ),
            ),
            const SizedBox(width: 4),
            TextButton(
              onPressed: onRetry,
              style: _readActionStyle(context),
              child: const Text('Retry'),
            ),
          ],
        ),
      ),
    );
  }
}

enum ReadSkeletonShape { list, detail, tiles }

/// Static placeholders; assistive technology announces only the loading label.
class ReadSkeleton extends StatelessWidget {
  const ReadSkeleton({
    super.key,
    required this.label,
    this.shape = ReadSkeletonShape.list,
  });
  const ReadSkeleton.tiles({super.key, required this.label})
    : shape = ReadSkeletonShape.tiles;

  final String label;
  final ReadSkeletonShape shape;

  @override
  Widget build(BuildContext context) {
    final theme = Theme.of(context);
    const gap = SizedBox(height: 8);
    const row = ReadCard(
      child: Column(
        crossAxisAlignment: CrossAxisAlignment.start,
        children: [
          _PlaceholderBar(.68, 16),
          gap,
          _PlaceholderBar(.38, 12),
        ],
      ),
    );
    return Semantics(
      container: true,
      liveRegion: true,
      excludeSemantics: true,
      label: label,
      child: Column(
        crossAxisAlignment: CrossAxisAlignment.stretch,
        children: [
          Text(label, style: theme.textTheme.bodyMedium),
          const SizedBox(height: 10),
          if (shape == ReadSkeletonShape.list)
            ...const [row, gap, row, gap, row]
          else if (shape == ReadSkeletonShape.detail)
            ...const [
              _PlaceholderBar(.74, 22),
              gap,
              _PlaceholderBar(.36, 12),
              SizedBox(height: 20),
              ReadCard(
                child: Column(
                  crossAxisAlignment: CrossAxisAlignment.start,
                  children: [
                    _PlaceholderBar(.34, 10),
                    gap,
                    _PlaceholderBar(.86, 16),
                    SizedBox(height: 16),
                    _PlaceholderBar(.26, 10),
                    gap,
                    _PlaceholderBar(.62, 16),
                  ],
                ),
              ),
            ]
          else ...[
            const _PlaceholderBar(.55, 12),
            const SizedBox(height: 16),
            LayoutBuilder(
              builder: (context, bounds) {
                final half = (bounds.maxWidth - 10) / 2;
                final em = MediaQuery.textScalerOf(
                  context,
                ).scale(theme.textTheme.labelLarge!.fontSize!);
                const tile = ReadCard(
                  child: Column(
                    crossAxisAlignment: CrossAxisAlignment.start,
                    children: [
                      _PlaceholderBar(.32, 24),
                      gap,
                      _PlaceholderBar(.74, 12),
                    ],
                  ),
                );
                if (half < 28 + 9 * em) {
                  return const Column(
                    crossAxisAlignment: CrossAxisAlignment.stretch,
                    children: [tile, gap, tile],
                  );
                }
                return const Row(
                  children: [
                    Expanded(child: tile),
                    SizedBox(width: 10),
                    Expanded(child: tile),
                  ],
                );
              },
            ),
          ],
        ],
      ),
    );
  }
}

class _PlaceholderBar extends StatelessWidget {
  const _PlaceholderBar(this.fraction, this.height);

  final double fraction, height;

  @override
  Widget build(BuildContext context) => FractionallySizedBox(
    alignment: AlignmentDirectional.centerStart,
    widthFactor: fraction,
    child: Container(
      height: height,
      decoration: BoxDecoration(
        color: Theme.of(context).colorScheme.outlineVariant,
        borderRadius: const BorderRadius.all(Radius.circular(4)),
      ),
    ),
  );
}
