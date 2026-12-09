class Caminhos:

    def __init__(self):
        self.caminho = []

    def add(self, no):
        if no in self.caminho:
            a = self.caminho.pop()
            while a != no:
                a = self.caminho.pop()
            self.caminho.append(no)
        else:
            self.caminho.append(no)

    def imprimeCaminho(self):
        for i in self.caminho:
            print(i)
if __name__ == '__main__':
    caminho = Caminhos()
    node = int(input())
    while node != 0:
        caminho.add(node)
        node = int(input())
    caminho.imprimeCaminho()
