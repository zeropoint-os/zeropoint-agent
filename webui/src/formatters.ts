export function formatBytes(value: number): string {
    if (!Number.isFinite(value) || value < 0) return '';
    const units = ['B', 'KiB', 'MiB', 'GiB', 'TiB', 'PiB'];
    let amount = value;
    let unit = 0;
    while (amount >= 1024 && unit < units.length - 1) {
        amount /= 1024;
        unit += 1;
    }
    const digits = amount >= 100 || unit === 0 ? 0 : amount >= 10 ? 1 : 2;
    return `${new Intl.NumberFormat(undefined, {
        maximumFractionDigits: digits,
    }).format(amount)} ${units[unit]}`;
}
