"""Utilidades GS1 EAN-13 (dígito de control y validación)."""


def ean13_check_digit(first12: str) -> int:
    """Dígito de control EAN-13 (pesos 1,3 alternos) a partir de los 12 primeros dígitos."""
    if len(first12) != 12 or not first12.isdigit():
        # Con 13 dígitos devolvería un número sin sentido en lugar de fallar.
        raise ValueError(f"Se esperaban los 12 primeros dígitos del EAN-13: {first12!r}")
    total = sum(int(d) * (3 if i % 2 else 1) for i, d in enumerate(first12))
    return (10 - total % 10) % 10


def is_valid_ean13(code: str) -> bool:
    return len(code) == 13 and code.isdigit() and ean13_check_digit(code[:12]) == int(code[12])
