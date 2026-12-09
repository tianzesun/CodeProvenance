def exea():
    global lmin, lmax, cmin, cmax, h, orig, dest, larg, comp, alt, c
    x = input()
    c = 0
    global l
    lmin, lmax, cmin, cmax, h = ler1()
    a, b = ler1()
    inp = 0
    while inp != ['-1']:
        l = []
        inp = input().split()
        if inp == ['-1']:
            print(c)
            return
        for j in inp:
            l = l + [int(j)]
        if l[0] != ['-1']:
            orig = l[0]
            dest = l[1]
            larg = l[2]
            comp = l[3]
            alt = l[4]
            if larg >= lmin and comp >= cmin and (alt >= h):
                c = c + 1

def ler1():
    inp = input().split()
    l = []
    for j in inp:
        l = l + [int(j)]
    return l
exea()
