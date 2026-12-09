def a():
    larg_min = 0
    larg_max = 0
    comp_min = 0
    comp_max = 0
    alt_min = 0
    origem = 0
    destino = 0
    larg = []
    comp = []
    alt = []
    cont = 0
    temp = []
    num_trocos = 0
    temp = convert()
    num_trocos = temp[0]
    temp = []
    temp = convert()
    larg_min = temp[0]
    larg_max = temp[1]
    comp_min = temp[2]
    comp_max = temp[3]
    alt_min = temp[4]
    temp = []
    temp = convert()
    origem = temp[0]
    detino = temp[1]
    temp = []
    temp = convert()
    while temp[0] != -1:
        larg.append(temp[2])
        comp.append(temp[3])
        alt.append(temp[4])
        if temp[2] >= larg_min and temp[3] >= comp_min and (temp[4] >= alt_min):
            cont = cont + 1
        temp = []
        temp = convert()
    print(cont)

def convert():
    h = []
    x = input()
    y = x.split()
    for i in range(0, len(y)):
        h.append(int(y[i]))
    return h
a()
