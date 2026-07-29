interface WarningsBannerProps {
    messages: string[];
}

/**
 * Prominent yellow banner displayed above the StatsOverview when the
 * backend returned warnings — e.g. the user uploaded a partial Instagram
 * export (Only "Connections + Personal info" selected with the silent
 * "Last 1 year" Date Range default that silently truncates data).
 *
 * Kept visually loud (yellow background, warning emoji) so the user
 * doesn't miss the fact that the numbers below are likely incorrect.
 */
export default function WarningsBanner({ messages }: WarningsBannerProps) {
    if (messages.length === 0) return null;

    return (
        <div
            role="alert"
            className="w-full bg-amber-50 border-2 border-amber-300 rounded-2xl p-5 md:p-6 flex flex-col gap-2 shadow-sm"
        >
            <div className="flex items-center gap-2">
                <span className="text-2xl" aria-hidden="true">
                    ⚠️
                </span>
                <p className="font-bold text-amber-900 text-base md:text-lg">
                    Heads up — your data may be incomplete
                </p>
            </div>
            <ul className="flex flex-col gap-2 pl-1">
                {messages.map((msg, i) => (
                    <li
                        key={i}
                        className="text-sm md:text-base text-amber-900 leading-relaxed"
                    >
                        {msg}
                    </li>
                ))}
            </ul>
        </div>
    );
}
