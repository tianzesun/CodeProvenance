def main():
    global origem, destino, nos, larg_min, larg_max, comp_min, comp_max, alt_min
    nos = ler_linha()
    larg_min, larg_max, comp_min, comp_max, alt_min = ler_linha()
    origem, destino = ler_linha()
    grafo = constroi_grafo()

def constroi_grafo():
    inp = ler_linha()
    count = 0
    grafo = {}
    while inp != [-1]:
        a, b, larg, comp, alt = inp
        if larg >= larg_min and alt >= alt_min:
            if comp >= comp_min:
                count += 1
                try:
                    grafo[a][b] = comp
                except:
                    grafo[a] = {}
                    grafo[a][b] = comp
                try:
                    grafo[b][a] = comp
                except:
                    grafo[b] = {}
                    grafo[b][a] = comp
        inp = ler_linha()
    print(count)

def ler_linha():
    inp = input().split()
    res = []
    for x in inp:
        res.append(int(x))
    return res
main()
