import 'package:flutter/material.dart';

import 'blue_hour.dart';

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

/// The footer, when present, is outside the card's action and owns its padding.
class ReadCard extends StatelessWidget {
  const ReadCard({
    super.key,
    required this.child,
    this.onTap,
    this.actionKey,
    this.selected = false,
    this.padding = const EdgeInsets.all(14),
    this.footer,
  });

  final Widget child;
  final VoidCallback? onTap;
  final Key? actionKey;
  final bool selected;
  final EdgeInsetsGeometry padding;
  final Widget? footer;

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
      child: footer == null
          ? content
          : Column(
              crossAxisAlignment: CrossAxisAlignment.stretch,
              mainAxisSize: MainAxisSize.min,
              children: [content, footer!],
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
    final (fill, ink) = switch (tone) {
      ChipTone.quiet => (roles.accent, roles.onAccent),
      ChipTone.success => (roles.success, roles.onSuccess),
      ChipTone.warning => (roles.warning, roles.onWarning),
    };
    return DecoratedBox(
      decoration: BoxDecoration(
        color: fill,
        borderRadius: const BorderRadius.all(Radius.circular(6)),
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

class ReadNotice extends StatelessWidget {
  const ReadNotice({
    super.key,
    required this.icon,
    required this.title,
    required this.message,
    this.action,
    this.onAction,
  }) : assert(onAction == null || action != null);

  final IconData icon;
  final String title, message;
  final String? action;
  final VoidCallback? onAction;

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

/// Static outlines; assistive technology announces only the loading label.
class ReadSkeleton extends StatelessWidget {
  const ReadSkeleton({super.key, required this.label}) : _tiles = false;
  const ReadSkeleton.tiles({super.key, required this.label}) : _tiles = true;

  final String label;
  final bool _tiles;

  @override
  Widget build(BuildContext context) {
    final theme = Theme.of(context);
    final outline = theme.colorScheme.outlineVariant;
    final row = ReadCard(
      child: Column(
        crossAxisAlignment: CrossAxisAlignment.start,
        children: [
          for (final fraction in const [0.6, 0.36])
            Padding(
              padding: const EdgeInsets.symmetric(vertical: 4),
              child: FractionallySizedBox(
                widthFactor: fraction,
                child: Container(
                  height: 10,
                  decoration: BoxDecoration(
                    border: Border.all(color: outline),
                    borderRadius: const BorderRadius.all(Radius.circular(4)),
                  ),
                ),
              ),
            ),
        ],
      ),
    );
    final stacked = Column(
      crossAxisAlignment: CrossAxisAlignment.stretch,
      children: [row, const SizedBox(height: 10), row],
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
          if (!_tiles)
            stacked
          else
            LayoutBuilder(
              builder: (context, bounds) {
                final half = (bounds.maxWidth - 10) / 2;
                final em = MediaQuery.textScalerOf(
                  context,
                ).scale(theme.textTheme.labelLarge!.fontSize!);
                if (half < 28 + 9 * em) return stacked;
                return Row(
                  children: [
                    Expanded(child: row),
                    const SizedBox(width: 10),
                    Expanded(child: row),
                  ],
                );
              },
            ),
        ],
      ),
    );
  }
}
