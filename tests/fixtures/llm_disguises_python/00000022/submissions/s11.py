def le_detalhes():
    l = input().split()
    l = numeriza(l)
    return (l[0], l[1], l[2], l[3], l[4])

def numeriza(l):
    for i in range(len(l)):
        l[i] = int(l[i])
    return l

def le_origem_destino():
    l = input().split()
    l = numeriza(l)
    return (l[0], l[1])

def le_linha():
    l = input().split()
    l = numeriza(l)
    if len(l) > 1:
        return (l[0], l[1], l[2], l[3], l[4])
    else:
        l.append(0)
        l.append(0)
        l.append(0)
        l.append(0)
        return (l[0], l[1], l[2], l[3], l[4])

def analisa_trajecto(grafo):
    maximo = 0
    l = input().split()
    l = numeriza(l)
    for i in range(1, l[0] - 1):
        if maximo < grafo[l[i]][l[i + 1]]:
            maximo = grafo[l[i]][l[i + 1]]
    print(maximo)
    return maximo

def infra():
    grafo = {}
    contador = 0
    numlocais = input()
    larguramin, larguramax, comprimentomin, comprimentomax, alturamin = le_detalhes()
    origem, destino = le_origem_destino()
    local_um, local_dois, largura, comprimento, altura = le_linha()
    while local_um != -1:
        if largura >= larguramin and comprimento >= comprimentomin and (altura >= alturamin):
            if local_um not in grafo:
                grafo[local_um] = {local_dois: largura}
            else:
                grafo[local_um][local_dois] = largura
            if local_dois not in grafo:
                grafo[local_dois] = {local_um: largura}
            else:
                grafo[local_dois][local_um] = largura
            contador += 1
        local_um, local_dois, largura, comprimento, altura = le_linha()
    print(contador)
infra()
