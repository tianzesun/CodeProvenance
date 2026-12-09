def comparar():
    first = input()
    second = input()
    limit = min(len(first), len(second))
    for pos in range(limit):
        if first[pos] != second[pos]:
            return (first[pos], second[pos])
    return 1
resultado = comparar()
if resultado == 1:
    print('Nenhum')
else:
    print(resultado[0] + resultado[1])
