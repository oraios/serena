export function menu(): string {
    return "menu";
}

menu.item = (label: string): string => `item ${label}`;
