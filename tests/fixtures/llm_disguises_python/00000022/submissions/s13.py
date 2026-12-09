def encomendaa():
    nl = input()
    nl = int(nl)
    x = []
    x = input().split()
    lmin = int(x[0])
    lmax = int(x[1])
    cmin = int(x[2])
    cmax = int(x[3])
    amin = int(x[4])
    source, end = input().split()
    source = int(source)
    end = int(end)
    passa = 0
    linha = input()
    while linha != '-1':
        ini, fim, tlmax, tcmax, tamax = linha.split()
        ini = int(ini)
        fim = int(fim)
        tlmax = int(tlmax)
        tcmax = int(tcmax)
        tamax = int(tamax)
        if lmin <= tlmax:
            if cmin <= tcmax:
                if amin <= tamax:
                    passa = passa + 1
        linha = input()
    print(passa)
encomendaa()
