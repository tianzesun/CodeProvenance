def tontas():
    lista = []
    ponto = int(input())
    while ponto != 0:
        for i in lista:
            if ponto == i:
                lista = apagar(lista, ponto)
                break
        lista.append(ponto)
        ponto = int(input())
    for v in lista:
        print('%s' % v)

def apagar(lista, ponto):
    u = len(lista) - 1
    while u != -1 and lista[u] != ponto:
        del lista[-1]
        u = u - 1
    del lista[-1]
    return lista
tontas()
