def encomenda():
    nlocais = int(input())
    line2 = input()
    line2 = line2.split(' ')
    lmin = int(line2[0])
    lmax = int(line2[1])
    cmin = int(line2[2])
    cmax = int(line2[3])
    hmin = int(line2[4])
    line3 = input()
    line3 = line3.split(' ')
    origem = line3[0]
    destino = line3[1]
    linefinal = input()
    resposta = 0
    while linefinal != '-1':
        linefinal = linefinal.split(' ')
        pontoi = linefinal[0]
        pontof = linefinal[1]
        l = int(linefinal[2])
        c = int(linefinal[3])
        h = int(linefinal[4])
        if verifica(lmin, lmax, cmin, cmax, hmin, l, c, h):
            resposta = resposta + 1
        linefinal = input()
    print(resposta)

def verifica(lmin, lmax, cmin, cmax, hmin, l, c, h):
    if l >= lmin:
        if c >= cmin:
            if h >= hmin:
                return True
    return False
encomenda()
